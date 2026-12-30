"""The web app. GET only reads; a POST to /act/<verb> presses a button (actions.py).

Forms work without JavaScript. Every request needs an allowed Host name, every POST the CSRF token, and on a bind that
is not loopback everything needs the login cookie. htmx is vendored (static/htmx.min.js, 2.0.4) and loaded, but
unused until D2.

Minor choice: no hx-boost. A boosted click is a background request: leaving while a slow page (/todo) is still
loading aborts it and shows as a failed request, and the browser never sees a page load. Plain links do neither.

Minor choice: no initiative filter yet (not in the D1 list of the design).

A running server rebuilds a snapshot of the project in the background. Todo (also the front page) is served from it,
and every page takes its waiting badge and counts from it, so those are a few seconds old at most on a project whose
snapshot takes a few seconds to build. Other pages read the project per request, and so do the /api views. Without
the server's lifespan (tests) there is no background thread and everything is read per request.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
import unicodedata
from bisect import bisect_right
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response
from jinja2 import Environment
from markupsafe import Markup, escape
from starlette.requests import ClientDisconnect

from campaign import guide
from ops import dry_run
from ops.campaigns import park_hash

from .actions import CLEARING, LABELS, MAX_TEXT, PARK_VERBS, TEXT_LABELS, Actions, Result, changed_since_approval
from .cards import Builder, campaign_buttons, park_buttons
from .model import Project, clean, close_mirrors
from .settings import Settings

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
{% if result %}<div class=outcome><p><b>{{result.label}}</b> {{result.ref}}: {{result.message}}</p>
{% if result.next %}<p>{{result.next}}</p>{% endif %}{% if result.would %}<p>It would have run:</p>
<ul>{% for w in result.would %}<li><code>{{w}}</code></li>{% endfor %}</ul>{% endif %}{{result.buttons}}</div>{% endif %}
<h1>{{title}}</h1>{% if age %}<p><small>as of {{age}}s ago</small></p>{% endif %}{% for head, rows in sections %}
{% if head == "Earlier" %}<details><summary>Earlier</summary>{% else %}<h2>{{head}}</h2>{% endif %}
<ul>{% for r in rows %}<li>{{r}}</li>{% else %}<li>none</li>{% endfor %}</ul>
{% if head == "Earlier" %}</details>{% endif %}{% endfor %}""")

CSS = ("body{font:15px sans-serif;max-width:60em;margin:auto;padding:1em}nav form{display:inline}"
       "li{white-space:pre-wrap;overflow-wrap:anywhere}.banner{background:#fd6;padding:.5em}.error{color:#b00}"
       ".card,.card li{white-space:normal}.card{margin-bottom:1.5em}.card pre,.card p{white-space:pre-wrap;margin:.3em 0}.card pre{max-height:30em;overflow:auto}"
       ".card form,.outcome form{display:inline-block;margin:.3em .5em .3em 0;vertical-align:top}textarea{display:block}"
       ".outcome{border:2px solid #777;padding:0 .8em}")

FORMS = Environment(autoescape=True).from_string("""{% for b in buttons %}<form method="post" action="/act/{{b.verb}}?ref={{b.ref|urlencode}}&back={{back|urlencode}}" data-action="{{b.verb}}" data-ref="{{b.ref}}"><input type="hidden" name="csrf" value="{{csrf}}"><input type="hidden" name="h" value="{{b.h}}">{% if b.verb in texts %}<label>{{texts[b.verb]}} <textarea name="text" rows="2" cols="40"></textarea></label>{% endif %}<button>{{labels[b.verb]}}</button></form>{% endfor %}""")

CARD = Environment(autoescape=True).from_string("""<div class=card><p>{{head}}</p><p><small>{{badge}}</small></p>
{% if desc %}<p>{{desc}}</p>{% endif %}{% for l in lines %}<p>{{l}}</p>{% endfor %}
{% for name, text in blocks %}<details open><summary>{{name}}</summary><pre>{{text}}</pre></details>{% endfor %}
{% for pr in prs %}<p><a href="{{pr[0]}}" rel="noreferrer">{{pr[1]}}</a></p>{% endfor %}{{forms}}
{% if steps %}<details><summary>Do it by hand</summary><ol>{% for s in steps %}<li><p>{{s}}</p></li>{% endfor %}</ol></details>{% endif %}</div>""")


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
    cards: dict
    at: float


# minor choice: room for MAX_TEXT characters at their largest once form-encoded (4 bytes of UTF-8, 3 characters
# each), with as much again, so a too long text normally gets the page that says so; a larger body is refused unread
MAX_BODY = 2 * 12 * MAX_TEXT
CSP = "default-src 'self'; img-src data:; form-action 'self'; frame-ancestors 'none'"


def create_app(meta, gh=None) -> FastAPI:
    settings = Settings(meta)      # raises when the bind needs a token and there is none
    actions = Actions(meta, gh)
    csrf = secrets.token_urlsafe(32)
    latest: dict = {"snap": None, "acted": 0.0}
    stop, ready = threading.Event(), threading.Event()
    worker: list[threading.Thread] = []

    def refresh():
        while not stop.is_set():
            began = time.monotonic()
            try:
                v = View()
                todo = v.p.todo()
                latest["snap"] = Snap(v, todo, v.cards(todo), began)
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
        s = latest["snap"]
        return s if s and s.at > latest["acted"] else None     # never show what an action has just changed

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    class View:
        """One request's data plus the id -> URL index used to link every id shown."""
        def __init__(self):
            self.p = Project(meta, gh=actions.view_gh)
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

        def cards(self, todo: list) -> dict:
            builder = Builder(self, actions)
            return {(t["kind"], str(t["ref"])): builder.card(t) for t in todo}

        def forms(self, buttons: list, back: str) -> Markup:
            return Markup(FORMS.render(buttons=buttons, back=back, csrf=csrf, labels=LABELS, texts=TEXT_LABELS))

        def render_card(self, c: dict, back: str) -> Markup:
            link = self.link
            return Markup(CARD.render(head=link(c["head"]), badge=c["badge"], desc=link(c["desc"]),
                                      lines=[link(x) for x in c["lines"]], prs=c["prs"],
                                      blocks=[(link(n), link(x)) for n, x in c["blocks"]],
                                      steps=[link(x) for x in c["steps"]], forms=self.forms(c["buttons"], back)))

        def unsettled(self, todo: list) -> list:
            """`todo` without the stopped items settled from this page today: a stopped item stays in the project's
            list until the runner moves its record on, but its card and its place in the counts go with the press."""
            settled = {(e.get("object"), e.get("hash")) for e in actions.history()
                       if e.get("ok") and e.get("cleared") and e.get("verb") in PARK_VERBS}
            pressed = {o for o, _ in settled}

            def done(t: dict) -> bool:
                ref = str(t["ref"])
                # the hash still being one that was pressed means the item has not stopped anew since
                return (t["kind"] == "parked" and ref in pressed
                        and any((ref, park_hash(actions.root(), ref, v)) in settled for v in PARK_VERBS))
            return [t for t in todo if not done(t)]

        def todo_cards(self, items: list, built: dict, back: str) -> list:
            """(section, card) of every item not already settled from this page."""
            builder = Builder(self, actions)
            return [(t["section"], self.render_card(built.get((t["kind"], str(t["ref"]))) or builder.card(t), back))
                    for t in self.unsettled(items)]

        def waiting_todo(self) -> list[dict]:
            s = snapshot()
            return s.todo if s else self.p.todo()

        def page(self, title, sections, status=200, todo=None, age=0, result=None):
            todo = self.unsettled(self.waiting_todo() if todo is None else todo)
            now = Project(meta)      # this view may be the shared snapshot: collect new errors apart from it
            usage = now.usage()
            html = PAGE.render(title=self.link(title), name=clean(title), dry=dry_run(), usage=usage, age=age,
                               waiting=sum(t["section"] != "earlier" for t in todo),
                               sections=[(h, [r if isinstance(r, Markup) else self.link(r) for r in rows])
                                         for h, rows in sections],
                               result=result,
                               errors=[self.link(e) for e in dict.fromkeys(self.p.errors + now.errors)])
            return HTMLResponse(html, status, headers={"Content-Security-Policy": CSP, "X-Frame-Options": "DENY",
                                                       "Cache-Control": "no-store"})

        def missing(self, what):
            return self.page("Not found", [("", [f"no such {what}"])], 404)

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
            waiting = sum(t["section"] != "earlier" and self.belongs(t, cid, epics) for t in self.unsettled(todo))
            status = "run-epic" if d["run"] else d["state"].get("status", "draft")
            return (f"{cid} [{status}] epics {done}/{len(epics)} done, "
                    f"waiting on you: {waiting}")

    def fields(d: dict) -> list[str]:
        return [f"{k}: {readable(v)}" for k, v in d.items()]

    def refuse(status: int, why: str) -> Response:
        return Response(why + "\n", status, media_type="text/plain")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # The access log prints the address: take the login token out of it, also for a request that is refused.
        if "t" in request.query_params:
            request.state.token = request.query_params["t"]
            request.scope["query_string"] = b"t=hidden"
        if not settings.host_allowed(request.headers.get("host", "")):
            return refuse(400, "this Host name is not allowed")
        if settings.login and request.url.path != "/login" and not settings.cookie_ok(request.cookies.get(settings.COOKIE)):
            return refuse(401, "log in first: open /login?t=<token>")
        return await call_next(request)

    @app.get("/login")
    def login(request: Request):
        t = getattr(request.state, "token", "")
        if not settings.login:
            return Response(status_code=303, headers={"Location": "/todo"})
        if not settings.token_ok(t):
            return refuse(401, "wrong token")
        r = Response(status_code=303, headers={"Location": "/todo", "Cache-Control": "no-store"})
        r.set_cookie(settings.COOKIE, settings.session, httponly=True, samesite="lax", max_age=30 * 86400)
        return r

    def shown(res: Result, back: str):
        """The page the button was on, fresh, with the outcome on top."""
        v = View()
        status = 409 if res.stale else 200
        buttons = []
        if res.out.ok and res.verb in ("campaign-approve", "start", "pause", "resume", "stop"):
            try:
                buttons = [b for b in campaign_buttons(actions.root(), res.ref) if b["verb"] in res.out.next_verbs
                           or (b["verb"], res.verb) in (("start", "campaign-approve"), ("start", "resume"), ("resume", "campaign-approve"), ("resume", "pause"), ("pause", "start"))]
            except Exception:  # noqa: BLE001 - the outcome still shows
                log.warning("no next buttons for %s", res.ref, exc_info=True)
        result = {"label": LABELS.get(res.verb, res.verb), "ref": v.link(res.ref), "message": v.link(res.out.message),
                  "next": v.link(res.next_step) if res.out.ok else "", "would": [v.link(w) for w in res.out.would],
                  "buttons": v.forms(buttons, back)}
        kind, _, key = back.partition(":")
        if kind == "c" and key in v.camps:
            return campaign_page(v, key, status, result)
        if kind == "i" and key in v.issues:
            return issue_page(v, key, status, result)
        items = v.p.todo()
        return todo_page(v, items, {}, status=status, result=result)

    @app.get("/act/{verb}")
    def press_by_get(verb: str):     # GET never acts: a followed or reloaded address just shows the list
        return Response(status_code=303, headers={"Location": "/todo"})

    @app.post("/act/{verb}")
    async def press(verb: str, request: Request, ref: str = "", back: str = "todo"):
        if verb not in LABELS:
            return refuse(404, "no such action")
        body = b""
        try:
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY:
                    return refuse(413, f"nothing was done: far too large (a text may have {MAX_TEXT} characters)")
        except ClientDisconnect:     # a body cut short: there is nobody to answer, and nothing to report
            return refuse(400, "nothing was done: the request was cut short")
        try:
            form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), max_num_fields=20).items()}
        except ValueError:
            return refuse(400, "bad form")
        if not hmac.compare_digest(form.get("csrf", "").encode(), csrf.encode()):
            return refuse(403, "nothing was done: the page is out of date (reload it) or the request is not from it")

        def work():
            res = actions.press(verb, ref, form.get("h", ""), form.get("text", ""))
            latest["acted"] = time.monotonic()
            return shown(res, back)
        return await run_in_threadpool(work)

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
        return as_json(Project(meta, gh=actions.view_gh).todo())

    @app.get("/api/snapshot")
    def api_snapshot():
        return as_json(Project(meta, gh=actions.view_gh).snapshot())

    def todo_page(v, items, built, age=0, status=200, result=None):
        cards = v.todo_cards(items, built, "todo")
        sections = [(name, [m for key_, m in cards if key_ == key]) for key, name in
                    (("needs", "Needs you now"), ("stopped", "Stopped"), ("earlier", "Earlier"))]
        def titled(ref) -> str:
            """The id with its issue's title (a waiting worker: its task's)."""
            ref = str(ref)
            title = v.issues.get(ref, v.issues.get(str(v.runs.get(ref, {}).get("task_id")), {})).get("title")
            return f"{ref} {clean(title)}" if title else ref

        cleared = [f"{e.get('time', '')[11:16]} {LABELS.get(e.get('verb'), e.get('verb'))} {titled(e.get('object'))}: {e.get('outcome')}"
                   for e in actions.history() if e.get("ok") and e.get("cleared") and e.get("verb") in CLEARING]
        if cleared:
            sections.append(("Cleared today", cleared))
        return v.page("Todo", sections, status, todo=items, age=age, result=result)

    def campaign_page(v, cid, status=200, result=None):
        d = v.camps.get(cid)
        if d is None:
            return v.missing("campaign")
        back = f"c:{cid}"
        controls, cards = [], []
        waiting = None
        try:
            buttons = campaign_buttons(actions.root(), cid)
            controls = [v.forms(buttons, back)] if buttons else []
            if note := changed_since_approval(actions.root(), cid):
                controls.insert(0, note)
            items = waiting = v.waiting_todo()
            # the campaign's own card would repeat the controls above
            mine = [t for t in items if str(t["ref"]) != cid and v.belongs(t, cid, v.epics_of(d))]
            cards = [m for _, m in v.todo_cards(mine, {}, back)]
        except (Exception, SystemExit) as e:  # noqa: BLE001 - a broken campaign still has its page
            v.p.errors.append(f"{cid}: {str(e)[:300]}")
        epics = [v.row(e) for e in v.epics_of(d)]
        return v.page(cid, [("Controls", controls), ("Waiting on you", cards), ("Epics", epics),
                            ("Campaign", fields(d["campaign"])), ("State", fields(d["state"])),
                            ("Decisions", list(map(decision, d["decisions"])))], status, todo=waiting, result=result)

    @app.get("/")
    @app.get("/todo")
    def todo():
        s = snapshot()
        if s:
            return todo_page(s.view, s.todo, s.cards, int(time.monotonic() - s.at))
        v = View()
        return todo_page(v, v.p.todo(), {})

    @app.get("/campaigns")
    def campaigns():
        v = View()
        t = v.waiting_todo()
        return v.page("Campaigns", [(head, [v.camp_row(c, t) for c, d in v.camps.items() if d["run"] == run])
                                    for head, run in (("All", False), ("Fix runs (run-epic)", True))], todo=t)

    @app.get("/campaigns/{cid}")
    def campaign(cid: str):
        return campaign_page(View(), cid)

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
        return issue_page(View(), iid)

    def issue_page(v, iid, status=200, result=None):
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
        cards, waiting = [], None
        try:
            items = waiting = v.waiting_todo()
            mine = [t for t in items if iid in (str(t["ref"]), t.get("task"), t.get("epic") if t["kind"] == "parked" else None)
                    # a waiting worker is listed under its dispatch id
                    or (t["kind"] == "waiting" and v.runs.get(str(t["ref"]), {}).get("task_id") == iid)]
            # an open gate of the owner's that the Todo list leaves out still has its actions here
            if not mine and v.issues[iid].get("issue_type") == "gate" and v.issues[iid].get("status") == "open" \
                    and actions.in_scope(v.issues[iid] | d):
                mine = [{"ref": iid, "kind": "gate", "title": d.get("title", ""), "section": "needs"}]
            cards = [m for _, m in v.todo_cards(mine, {}, f"i:{iid}")]
        except (Exception, SystemExit) as e:  # noqa: BLE001 - the issue itself still shows
            v.p.errors.append(f"actions: {str(e)[:300]}")
        return v.page(iid, [("Actions", cards), ("Issue", fields(d)), *links, ("Children", kids), ("Comments", said),
                            ("Campaigns", refs), ("Dispatches", runs)], status, todo=waiting, result=result)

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
