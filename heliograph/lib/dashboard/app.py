"""GET-only web app. No htmx: D1 has no dynamic behaviour, so nothing is vendored (minor choice)."""
from __future__ import annotations

import json
import re
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment
from markupsafe import Markup, escape

from ops import dry_run

from .model import Project

TOKEN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._#-]*[A-Za-z0-9])?")

PAGE = Environment(autoescape=True).from_string("""<!doctype html><meta charset=utf-8><title>{{title}}</title>
<link rel=icon href="data:,"><link rel=stylesheet href=/style.css>
<nav><a href=/todo>Todo</a> <a href=/campaigns>Campaigns</a> <a href=/epics>Epics</a> <a href=/issues>Issues</a>
<form action=/search><input name=q placeholder="id or title"></form></nav>
{% if dry %}<p class=banner>DRY RUN: nothing will be changed</p>{% endif %}
{% for e in errors %}<p class=error>{{e}}</p>{% endfor %}
<h1>{{title}}</h1>{% for head, rows in sections %}<h2>{{head}}</h2><ul>{% for r in rows %}<li>{{r}}</li>{% else %}<li>none</li>{% endfor %}</ul>{% endfor %}""")

CSS = ("body{font:15px sans-serif;max-width:60em;margin:auto;padding:1em}nav form{display:inline}"
       "li{white-space:pre-wrap;overflow-wrap:anywhere}.banner{background:#fd6;padding:.5em}.error{color:#b00}")


def create_app(meta) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    class View:
        """One request's data plus the id -> URL index used to link every id shown."""
        def __init__(self):
            self.p = Project(meta)
            self.issues = self.p.issues()
            self.camps = self.p.campaigns()
            self.agents = self.p.identities()
            self.runs = self.p.dispatches()
            self.urls = {}
            for kind, ids in (("agents", self.agents), ("dispatches", self.runs), ("campaigns", self.camps), ("beads", self.issues)):
                self.urls.update({i: f"/{kind}/{quote(i, safe='')}" for i in ids})

        def link(self, text) -> Markup:
            text, out, last = str(text), [], 0
            for m in TOKEN.finditer(text):
                tok = m.group()
                key = tok if tok in self.urls else tok.split("#")[0].removeprefix("task-")
                if key in self.urls:
                    out += [escape(text[last:m.start()]), Markup('<a href="{}">{}</a>').format(self.urls[key], tok)]
                    last = m.end()
            return Markup("").join(out + [escape(text[last:])])

        def row(self, i: str) -> str:
            it = self.issues.get(i, {})
            return f"{i} [{it.get('status', '?')}] {it.get('title', '')}"

        def page(self, title, sections, status=200):
            html = PAGE.render(title=self.link(title), dry=dry_run(), errors=[self.link(e) for e in self.p.errors],
                               sections=[(h, [self.link(r) for r in rows]) for h, rows in sections])
            return HTMLResponse(html, status, headers={"Content-Security-Policy": "default-src 'self'; img-src data:"})

        def missing(self, what):
            return self.page("Not found", [("", [f"no such {what}"])], 404)

    def fields(d: dict) -> list[str]:
        return [f"{k}: {v if isinstance(v, str) else json.dumps(v, default=str)}" for k, v in d.items()]

    @app.get("/style.css")
    def style():
        return Response(CSS, media_type="text/css")

    @app.get("/api/todo")
    def api_todo():
        return JSONResponse(Project(meta).todo())

    @app.get("/")
    @app.get("/todo")
    def todo():
        v = View()
        items = v.p.todo()
        return v.page("Todo", [(name, [f"{t['ref']} ({t['kind']}) {t['title']}\n" + "\n".join(t.get("steps") or [])
                                       for t in items if t["section"] == key])
                               for key, name in (("needs", "Needs you"), ("stopped", "Stopped"), ("earlier", "Earlier"))])

    @app.get("/campaigns")
    def campaigns():
        v = View()
        return v.page("Campaigns", [("All", [f"{c} [{d['state'].get('status', 'draft')}]" for c, d in v.camps.items()])])

    @app.get("/campaigns/{cid}")
    def campaign(cid: str):
        v = View()
        d = v.camps.get(cid)
        if d is None:
            return v.missing("campaign")
        return v.page(cid, [("Campaign", fields(d["campaign"])), ("State", fields(d["state"]))])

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
        v, n = View(), q.strip().lower()
        hits = [v.row(i) for i, x in v.issues.items() if n and (n in i.lower() or n in str(x.get("title", "")).lower())]
        return v.page(f"Search: {q}", [("Results", hits)])

    @app.get("/beads/{iid}.json")
    def bead_json(iid: str):
        p = Project(meta)
        d = p.issue(iid) if iid in p.issues() else None
        return JSONResponse(d) if d else JSONResponse({"error": "not found"}, 404)

    @app.get("/beads/{iid}")
    def bead(iid: str):
        v = View()
        if iid not in v.issues:
            return v.missing("issue")
        d = v.p.issue(iid) or v.issues[iid]
        kids = [v.row(i) for i in v.issues if i.startswith(iid + ".")]
        return v.page(iid, [("Issue", fields(d)), ("Children", kids)])

    @app.get("/agents/{name}")
    def agent(name: str):
        v = View()
        if name not in v.agents:
            return v.missing("identity")
        return v.page(name, [("Identity", [v.agents[name]])])

    @app.get("/dispatches/{did}")
    def dispatch(did: str):
        v = View()
        if did not in v.runs:
            return v.missing("dispatch")
        return v.page(did, [("Dispatch", fields(v.runs[did]))])

    return app
