"""GET-only web app. htmx is vendored (static/htmx.min.js, 2.0.4) and loaded, but unused until D2.

Minor choice: no hx-boost. A boosted click is a background request: leaving while a slow page (/todo) is still
loading aborts it and shows as a failed request, and the browser never sees a page load. Plain links do neither.

Minor choice: no initiative filter yet (not in the D1 list of the design).

A running server rebuilds a snapshot of the project in the background. Todo (also the front page) is served from it,
and every page takes its waiting badge and counts from it, so those are a few seconds old at most on a project whose
snapshot takes a few seconds to build. Other pages read the project per request, and so do the /api views. Without
the server's lifespan (tests) there is no background thread and everything is read per request.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
from bisect import bisect_right
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, Response
from jinja2 import Environment
from markupsafe import Markup, escape

from campaign import guide
from ops import dry_run

from .model import Project, clean, close_mirrors

log = logging.getLogger(__name__)
# any letter, not only ASCII: identity names are multilingual, and a project prefix may hold "_".
# \w leaves out combining marks (Hindi vowel signs, decomposed accents) and the zero-width joiners some scripts
# spell names with, so they are listed: without them such a name is cut apart and never matched.
JOINERS = "\u200c\u200d" + "".join(c for c in map(chr, [*range(0x300, 0x20000), *range(0xE0100, 0xE01F0)])
                                   if unicodedata.category(c)[0] == "M")
TOKEN = re.compile(rf"[\w.#\-{JOINERS}]+")
# Characters that show as nothing: the two joiners, the grapheme joiner and the variation selectors. An id or name
# may end or start next to one (Persian writes a suffix after a zero-width non-joiner). Minor choice: a name that
# holds one itself still wins, because the longest known match is tried first. Accents are not here: they change
# the letter.
INVISIBLE = frozenset(map(chr, [0x200C, 0x200D, 0x34F, 0x180B, 0x180C, 0x180D, 0x180F,
                                *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)]))
CHILD = re.compile(r"\.\d")
SEP = "-._#"
# minor choice: a new snapshot starts this long after the last one started, or PAUSE_S after it finished if that is
# later. A copy is then at most REFRESH_S or so plus two builds old: under 10s while a build takes up to 4s. The
# price on a large project is a build running most of the time.
REFRESH_S = 4
PAUSE_S = 1
URL = re.compile(r"""(https?://[^\s<>"'`\\]+)""")
HTMX = Path(__file__).with_name("static") / "htmx.min.js"

PAGE = Environment(autoescape=True).from_string("""<!doctype html><meta charset="utf-8"><title>{{name}}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="htmx-config" content='{"includeIndicatorStyles":false}'>
<link rel="icon" href="data:,"><link rel="stylesheet" href="/style.css"><script src="/htmx.min.js"></script>
<body>
<nav><a href="/todo">Todo <b>{{waiting}}</b></a> <a href="/campaigns">Campaigns</a> <a href="/epics">Epics</a>
<a href="/issues">Issues</a> <a href="/search">Search</a>
<form action="/search"><input name="q" placeholder="id or title"></form> <small>{{usage}}</small></nav>
{% if dry %}<p class=banner>DRY RUN: nothing will be changed</p>{% endif %}
{% for e in errors %}<p class=error>{{e}}</p>{% endfor %}
<h1>{{title}}</h1>{% if age %}<p><small>as of {{age}}s ago</small></p>{% endif %}{% for head, rows in sections %}
{% if head == "Earlier" %}<details><summary>Earlier</summary>{% else %}<h2>{{head}}</h2>{% endif %}
<ul>{% for r in rows %}<li>{{r}}</li>{% else %}<li>none</li>{% endfor %}</ul>
{% if head == "Earlier" %}</details>{% endif %}{% endfor %}""")

CSS = ("body{font:15px sans-serif;max-width:60em;margin:auto;padding:1em}nav form{display:inline}"
       "li{white-space:pre-wrap;overflow-wrap:anywhere}.banner{background:#fd6;padding:.5em}.error{color:#b00}")


def as_json(data, status=200) -> Response:
    # ascii output: lone surrogates in a project file cannot break the response
    return Response(json.dumps(data, default=str), status, media_type="application/json")


def split_url(url: str) -> tuple[str, str]:
    """A matched URL and the punctuation after it that belongs to the sentence."""
    end = len(url)
    extra = {c: url.count(c) - url.count(o) for o, c in ("()", "[]", "{}")}
    while end:
        c = url[end - 1]
        if c in extra and extra[c] > 0:
            extra[c] -= 1
        elif c not in ".,;:!?*_":
            break
        end -= 1
    return url[:end], url[end:]


def fold(text: str) -> str:
    """For search: ignores case and how accented letters are encoded."""
    return unicodedata.normalize("NFC", text.casefold())


def find_ids(token: str, known, longest: int | None = None, escaped: bool = False) -> list[tuple[int, int]]:
    """Spans of known ids in a token, also inside names such as agent-<name> or <dispatch>-<worker>-<task>.

    `escaped`: the token follows a backslash, so it may start with the letter of a literal \\n, \\r or \\t.
    Linear in the token: ids do not start with a separator and only ends within `longest` characters are tried.
    """
    if longest is None:
        longest = max(map(len, known), default=0)
    starts = [0] + [i + 1 for i, c in enumerate(token) if c in SEP]
    if escaped and token[:1] in ("n", "r", "t"):
        starts.insert(1, 1)
    ends = [i for i, c in enumerate(token) if c in SEP]
    if not token.isascii():     # text written without spaces (e.g. Japanese) against an ASCII id
        edges, ascii_ = [], token[0].isascii()
        for i in range(1, len(token)):
            # a mark or joiner belongs to the letter before it: "e" + combining accent is not such a boundary
            if token[i] not in JOINERS and token[i].isascii() != ascii_:
                edges.append(i)
                ascii_ = not ascii_
        unseen = [i for i, c in enumerate(token) if c in INVISIBLE]
        starts = sorted({*starts, *edges, *(i + 1 for i in unseen)})
        ends = sorted({*ends, *edges, *unseen})
    ends.append(len(token))
    out, last = [], 0
    for a in starts:
        if a < last or a >= len(token) or token[a] in SEP:
            continue
        for k in range(bisect_right(ends, a + longest) - 1, bisect_right(ends, a) - 1, -1):
            b = ends[k]
            # "pl-x.2" is a different (child) issue than "pl-x"
            if token[a:b] in known and not CHILD.match(token, b):
                out.append((a, b))
                last = b
                break
    return out


def readable(v, indent: str = "") -> str:
    """Nested project data as indented text. Not JSON: its \\n escapes would glue a letter onto a following id."""
    if isinstance(v, dict) and v:
        return "".join(f"\n{indent}{k}: {readable(x, indent + '  ')}" for k, x in v.items())
    if isinstance(v, list) and v:
        return "".join(f"\n{indent}- {readable(x, indent + '  ')}" for x in v)
    return v if isinstance(v, str) else str(v)


def decision(line: str) -> str:
    """One decisions.jsonl line; shown as it is when it is not JSON."""
    try:
        return readable(json.loads(line)).strip()
    except (ValueError, RecursionError):
        return line


class Snap(NamedTuple):
    view: object
    todo: list
    at: float


def create_app(meta) -> FastAPI:
    latest: dict = {"snap": None}
    stop, ready = threading.Event(), threading.Event()
    worker: list[threading.Thread] = []

    def refresh():
        while not stop.is_set():
            began = time.monotonic()
            try:
                v = View()
                latest["snap"] = Snap(v, v.p.todo(), began)
            except Exception:  # noqa: BLE001 - keep refreshing; requests fall back to reading the project
                log.exception("snapshot refresh failed")
                latest["snap"] = None
            ready.set()
            stop.wait(max(REFRESH_S - (time.monotonic() - began), PAUSE_S))

    # on SIGTERM uvicorn runs this but not atexit, so the copy of .beads is removed here too
    @asynccontextmanager
    async def lifespan(_app):
        stop.clear()
        ready.clear()
        worker.append(threading.Thread(target=refresh, daemon=True))
        worker[-1].start()
        yield
        stop.set()
        worker.pop().join(timeout=60)
        latest["snap"] = None
        close_mirrors()

    def snapshot() -> Snap | None:
        """The background copy, or None when there is no thread to keep one fresh."""
        if not worker:
            return None
        ready.wait(timeout=60)
        return latest["snap"]

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    class View:
        """One request's data plus the id -> URL index used to link every id shown."""
        def __init__(self):
            self.p = Project(meta)
            self.issues = self.p.issues()
            self.camps = self.p.campaigns()
            # deleted issues get a page but stay out of the lists and search (minor choice)
            self.deleted = {i: d for i, d in self.p.deleted().items() if i not in self.issues}
            self.agents = self.p.identities()
            self.runs = self.p.dispatches()
            for d in self.runs.values():     # a worker named by a dispatch has a page even without identity.md
                if isinstance(d.get("worker"), str) and d["worker"]:
                    self.agents.setdefault(d["worker"], "no identity.md")
            for did, where in self.p.mentions().items():
                self.runs.setdefault(did, {"dispatch_id": did, "log files": "none", "mentioned in": where})
            self.urls = {}
            for kind, ids in (("agents", self.agents), ("dispatches", self.runs), ("campaigns", self.camps),
                              ("i", self.deleted), ("i", self.issues)):
                self.urls.update({i: f"/{kind}/{quote(i, safe='')}" for i in ids})
            self.longest = max(map(len, self.urls), default=0)

        def link(self, text) -> Markup:
            """Escaped text with URLs and known ids linked. An id inside a URL stays part of the URL's link."""
            out = []
            for n, part in enumerate(URL.split(clean(text))):
                if n % 2:
                    url, rest = split_url(part)
                    out += [Markup('<a href="{0}" rel="noreferrer">{0}</a>').format(url), self.link_ids(rest)]
                else:
                    out.append(self.link_ids(part))
            return Markup("").join(out)

        def link_ids(self, text: str) -> Markup:
            out, last = [], 0
            for m in TOKEN.finditer(text):
                escaped = text[m.start() - 1:m.start()] == "\\"
                for a, b in find_ids(m.group(), self.urls, self.longest, escaped):
                    a, b = a + m.start(), b + m.start()
                    out += [escape(text[last:a]), Markup('<a href="{}">{}</a>').format(self.urls[text[a:b]], text[a:b])]
                    last = b
            return Markup("").join(out + [escape(text[last:])])

        def row(self, i: str) -> str:
            it = self.issues.get(i, {})
            return f"{i} [{it.get('status', '?')}] {it.get('title', '')}"

        def holds(self, camp: dict, iid: str) -> bool:
            """Whether the campaign names this id itself, not only a longer one such as <iid>0."""
            return any(m.group()[a:b] == iid for m in TOKEN.finditer(readable(camp))
                       for a, b in find_ids(m.group(), self.urls, self.longest))

        def waiting_todo(self) -> list[dict]:
            s = snapshot()
            return s.todo if s else self.p.todo()

        def page(self, title, sections, status=200, todo=None, age=0):
            todo = self.waiting_todo() if todo is None else todo
            now = Project(meta)      # this view may be the shared snapshot: collect new errors apart from it
            usage = now.usage()
            html = PAGE.render(title=self.link(title), name=clean(title), dry=dry_run(), usage=usage, age=age,
                               waiting=sum(t["section"] != "earlier" for t in todo),
                               sections=[(h, [self.link(r) for r in rows]) for h, rows in sections],
                               errors=[self.link(e) for e in dict.fromkeys(self.p.errors + now.errors)])
            return HTMLResponse(html, status, headers={"Content-Security-Policy": "default-src 'self'; img-src data:"})

        def missing(self, what):
            return self.page("Not found", [("", [f"no such {what}"])], 404)

        def card(self, t: dict) -> str:
            desc = str(self.issues.get(t["ref"], {}).get("description") or "").strip().split("\n")[0]
            lines = [f"{t['ref']} [{t['kind']}] {t['title']} (unblocks {t.get('unblocks') or 0})", desc,
                     *map(str, t.get("steps") or [])]
            return "\n".join(x for x in lines if x)

        def epics_of(self, camp: dict) -> list[str]:
            # several nodes (charter, gate, experiment) share an epic: list and count it once
            items = camp["campaign"].get("items") or []
            return list(dict.fromkeys(str(i["epic"]) for i in items if isinstance(i, dict) and i.get("epic")))

        def belongs(self, t: dict, cid: str, epics: list[str]) -> bool:
            """A todo item of this campaign: its own, or a gate, task or worker under one of its epics."""
            ref = str(t["ref"])
            if ref == cid or t.get("campaign") == cid:
                return True
            run = self.runs.get(ref, {})
            issue = self.issues.get(ref, {})
            of = [ref, t.get("epic"), run.get("epic_id"), run.get("task_id"), issue.get("parent"),
                  guide._epic_of(issue) if issue else None]
            return any(str(x) == e or str(x).startswith(e + ".") for x in of if x for e in epics)

        def camp_row(self, cid: str, todo: list) -> str:
            d = self.camps[cid]
            epics = self.epics_of(d)
            done = sum(self.issues.get(e, {}).get("status") == "closed" for e in epics)
            waiting = sum(t["section"] != "earlier" and self.belongs(t, cid, epics) for t in todo)
            status = "run-epic" if d["run"] else d["state"].get("status", "draft")
            return (f"{cid} [{status}] epics {done}/{len(epics)} done, "
                    f"waiting on you: {waiting}")

    def fields(d: dict) -> list[str]:
        return [f"{k}: {readable(v)}" for k, v in d.items()]

    @app.get("/style.css")
    def style():
        return Response(CSS, media_type="text/css")

    # pages name a data: icon, but a browser still asks for this one on the JSON views
    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    @app.get("/htmx.min.js")
    def htmx():
        return Response(HTMX.read_bytes(), media_type="text/javascript")

    @app.get("/api/todo")
    def api_todo():
        return as_json(Project(meta).todo())

    @app.get("/api/snapshot")
    def api_snapshot():
        return as_json(Project(meta).snapshot())

    @app.get("/")
    @app.get("/todo")
    def todo():
        s = snapshot()
        v = s.view if s else View()
        items = s.todo if s else v.p.todo()
        return v.page("Todo", [(name, [v.card(t) for t in items if t["section"] == key]) for key, name in
                               (("needs", "Needs you now"), ("stopped", "Stopped"), ("earlier", "Earlier"))], todo=items,
                      age=int(time.monotonic() - s.at) if s else 0)

    @app.get("/campaigns")
    def campaigns():
        v = View()
        t = v.waiting_todo()
        return v.page("Campaigns", [(head, [v.camp_row(c, t) for c, d in v.camps.items() if d["run"] == run])
                                    for head, run in (("All", False), ("Fix runs (run-epic)", True))], todo=t)

    @app.get("/campaigns/{cid}")
    def campaign(cid: str):
        v = View()
        d = v.camps.get(cid)
        if d is None:
            return v.missing("campaign")
        epics = [v.row(e) for e in v.epics_of(d)]
        return v.page(cid, [("Epics", epics), ("Campaign", fields(d["campaign"])), ("State", fields(d["state"])),
                            ("Decisions", list(map(decision, d["decisions"])))])

    @app.get("/epics")
    def epics():
        v = View()
        return v.page("Epics", [("All", [v.row(i) for i, x in v.issues.items() if x.get("issue_type") == "epic"])])

    @app.get("/issues")
    def issues():
        v = View()
        return v.page("Issues", [("All", [v.row(i) for i in v.issues])])

    @app.get("/search")
    def search(q: str = ""):
        v, n = View(), fold(q.strip())
        hits = [v.row(i) for i, x in v.issues.items()
                if n and any(n in fold(str(s)) for s in (i, x.get("title", ""), x.get("description") or ""))]
        return v.page(f"Search: {q}", [("Results", hits)])

    # /i/<id> is the issue page every link uses (the design's name); /beads/<id> is kept as an alias
    @app.get("/i/{iid}.json")
    @app.get("/beads/{iid}.json")
    def bead_json(iid: str):
        p = Project(meta)
        d = p.issue(iid) if iid in p.issues() else None
        return as_json(d) if d else as_json({"error": "not found"}, 404)

    @app.get("/i/{iid}")
    @app.get("/beads/{iid}")
    def bead(iid: str):
        v = View()
        if iid in v.deleted:
            return v.page(iid, [("Deleted issue", fields(v.deleted[iid]))])
        if iid not in v.issues:
            return v.missing("issue")
        d = dict(v.p.issue(iid) or v.issues[iid])
        comments = d.pop("comments", None) or []
        deps = [("Blocked by / parent", d.pop("dependencies", None)), ("Blocks / children", d.pop("dependents", None))]
        kids = [v.row(i) for i in v.issues if i.startswith(iid + ".")]
        links = [(h, [f"{x.get('id')} ({x.get('dependency_type')}) {x.get('title', '')}" if isinstance(x, dict) else str(x)
                      for x in rows or []]) for h, rows in deps]
        refs = [c for c, x in v.camps.items() if v.holds(x["campaign"], iid)]
        runs = [f"{k} {x.get('worker', '')} {x.get('action', '')}" for k, x in v.runs.items() if x.get("task_id") == iid]
        said = [f"{c.get('author')} {c.get('created_at')}\n{c.get('text')}" for c in comments if isinstance(c, dict)]
        return v.page(iid, [("Issue", fields(d)), *links, ("Children", kids), ("Comments", said),
                            ("Campaigns", refs), ("Dispatches", runs)])

    @app.get("/agents/{name}")
    def agent(name: str):
        v = View()
        if name not in v.agents:
            return v.missing("identity")
        runs = [f"{k} {x.get('task_id', '')} {x.get('action', '')}" for k, x in v.runs.items() if x.get("worker") == name]
        return v.page(name, [("Identity", [v.agents[name]]), ("Dispatches", runs)])

    @app.get("/dispatches/{did}")
    def dispatch(did: str):
        v = View()
        if did not in v.runs:
            return v.missing("dispatch")
        return v.page(did, [("Dispatch", fields(v.runs[did]))])

    return app
