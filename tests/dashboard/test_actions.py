"""D3: the buttons. Real br on the seeded project; gh is faked; no worker or campaign runner is really started."""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

import pytest

pytest.importorskip("fastapi")
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "heliograph" / "lib"), str(HERE)]

from fastapi.testclient import TestClient  # noqa: E402

import ops  # noqa: E402
from dashboard import ghview  # noqa: E402
from channels.base import FileChannel  # noqa: E402
from channels.bridge import Bridge, default_br, default_run  # noqa: E402
from dashboard.actions import LABELS  # noqa: E402
from dashboard.app import create_app  # noqa: E402
from ops import campaigns as opcamp, gates as opgates  # noqa: E402
from seed_project import seed  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("br"), reason="needs br")
BASE = "http://127.0.0.1:7340"
FORM = re.compile(r'<form method="post" action="([^"]+)" data-action="([\w-]+)" data-ref="([^"]+)">(.*?)</form>', re.S)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = tmp_path_factory.mktemp("actions") / "p"
    return root, seed(root, buttons=True)


@pytest.fixture
def proj(template, tmp_path, monkeypatch):
    src, ids = template
    root = tmp_path / "p"
    shutil.copytree(src, root)
    monkeypatch.delenv(ops.ENV, raising=False)
    launched = []
    real = opcamp.launch
    monkeypatch.setattr(opcamp, "launch", lambda meta, cdir, cid: real(meta, cdir, cid) if ops.dry_run()
                        else launched.append(cid) or ops.Outcome(True, f"start {cid}", ("s", "p")))
    return root, ids, launched


class Gh:
    def __init__(self, state="OPEN"):
        self.state, self.calls = state, []

    def __call__(self, args, cwd=None):
        self.calls.append(args)
        assert args[:2] == ["pr", "view"]     # gh is only read
        if self.state is None:
            return None
        return json.dumps({"state": self.state, "mergeable": "MERGEABLE", "title": "Demo PR", "url": "u"})


def client(root, gh=None):
    return TestClient(create_app(root, gh=gh or Gh()), base_url=BASE)


def forms(page):
    out = {}
    for url, verb, ref, body in FORM.findall(page):
        data = dict(re.findall(r'name="(\w+)" value="([^"]*)"', body))
        out[verb, ref] = (unescape(url), data, unescape(re.search(r"<button>(.*?)</button>", body)[1]), body)
    return out


def press(c, form, **extra):
    url, data, *_ = form
    return c.post(url, content=urlencode({**data, **extra}), headers={"content-type": "application/x-www-form-urlencoded"})


def show(root, iid):
    return default_br(root)("show", iid)[0]


def audit(root):
    f = root / ".heliograph" / "dashboard-actions.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def files(root):
    return {str(f): f.read_bytes() for f in root.rglob("*") if f.is_file() and ".git" not in f.parts}


def test_every_button_shows_with_telegram_names(proj):
    root, ids, _ = proj
    c = client(root)
    got = forms(c.get("/todo").text)
    for cid in ("c-demo-1", "c-demo-2", "c-demo-3"):
        got.update(forms(c.get(f"/campaigns/{cid}").text))
    names = {verb: f[2] for (verb, _), f in got.items()}
    assert names == {"approve": "Approve", "revise": "Revise", "comment": "Comment", "check-merged": "Check merged",
                     "campaign-approve": "Approve campaign", "start": "Start campaign", "pause": "Pause",
                     "resume": "Resume", "stop": "Stop", "retry": "Retry", "drop": "Drop", "answer": "Answer",
                     "accept-defaults": "Accept defaults", "resume-worker": "Resume"}
    for (verb, _), f in got.items():
        assert ("<label>" in f[3] and 'name="text"' in f[3]) == (verb in ("revise", "comment", "answer"))
    page = c.get("/todo").text
    for part in ("Do it by hand", "Open PR #1", "Demo PR", "state OPEN", "blue or green?", "the build broke"):
        assert part in page, part


def test_approve_once_logged_and_cleared(proj):
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)["approve", ids["gate"]]
    r = press(c, f)
    assert r.status_code == 200 and "Cleared today" in r.text
    g = show(root, ids["gate"])
    assert g["status"] == "closed" and g["close_reason"] == "approved: via dashboard"
    again = press(c, f)
    assert again.status_code == 409 and "this changed" in again.text
    assert [(e["verb"], e["ok"]) for e in audit(root)] == [("approve", True), ("approve", False)]


def test_revise_comment_and_blocked_gate(proj):
    root, ids, _ = proj
    c = client(root)
    press(c, forms(c.get("/todo").text)["comment", ids["gate"]], text="-looks <odd> \u2603\x00")
    assert any("[via dashboard] -looks <odd> \u2603" == x["text"] for x in show(root, ids["gate"])["comments"])
    f = forms(c.get("/todo").text)
    assert "nothing recorded" in press(c, f["revise", ids["gate"]], text="  ").text
    br = default_br(root)
    br("dep", "add", ids["gate"], ids["task"], json=False)
    f = forms(c.get("/todo").text)
    assert ("approve", ids["gate"]) not in f
    press(c, f["revise", ids["gate"]], text="smaller")
    g = show(root, ids["gate"])
    assert g["status"] == "open" and any(x["text"] == "revise: smaller (via dashboard)" for x in g["comments"])


def test_merge_gate_needs_a_merged_pr(proj):
    root, ids, _ = proj
    gh, gid = Gh("OPEN"), ids["build_gate"]
    c = client(root, gh)
    f = forms(c.get("/todo").text)["check-merged", gid]
    assert "still OPEN" in press(c, f).text
    gh.state = None
    assert "could not check" in press(c, f).text
    gh.state = "MERGED"
    approve = forms(c.get("/todo").text)["approve", gid]
    gh.state = "OPEN"
    assert "not approved" in press(c, approve).text and show(root, gid)["status"] == "open"
    gh.state = "MERGED"
    press(c, approve)
    assert show(root, gid)["status"] == "closed"


def test_changed_things_are_refused(proj):
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)
    default_br(root)("update", ids["gate"], "--title", "Something else", json=False)
    (root / "campaigns" / "c-demo-1" / "STOP").write_text("x")
    state = root / "campaigns" / "c-demo-2" / "state.json"
    state.write_text(state.read_text().replace("the build broke", "it broke differently"))
    before = files(root / "campaigns")
    for key in (("approve", ids["gate"]), ("campaign-approve", "c-demo-1"), ("retry", ids["stuck"])):
        r = press(c, f[key])
        assert r.status_code == 409 and "this changed" in r.text, key
    assert files(root / "campaigns") == before and show(root, ids["gate"])["status"] == "open"


def test_campaign_controls(proj):
    root, ids, launched = proj
    c = client(root)

    def go(cid, verb):
        r = press(c, forms(c.get(f"/campaigns/{cid}").text)[verb, cid])
        assert r.status_code == 200 and "failed" not in r.text.split("<h1>")[0], r.text[:2000]

    go("c-demo-1", "campaign-approve")
    go("c-demo-1", "start")
    assert launched == ["c-demo-1"]
    go("c-demo-2", "pause")
    assert (root / "campaigns" / "c-demo-2" / "PAUSE").exists()
    go("c-demo-2", "resume")
    assert not (root / "campaigns" / "c-demo-2" / "PAUSE").exists()
    go("c-demo-2", "stop")
    assert (root / "campaigns" / "c-demo-2" / "STOP").exists()


def test_stopped_items_and_waiting_worker(proj, monkeypatch):
    root, ids, launched = proj
    dispatched = []
    from dashboard.actions import Actions
    monkeypatch.setattr(Actions, "_dispatch", lambda self, argv: dispatched.append(argv) or "")
    state = root / "campaigns" / "c-demo-2" / "state.json"
    st = json.loads(state.read_text())
    st.update(status="halted", halted={"reason": "awaiting human"})
    state.write_text(json.dumps(st))
    c = client(root)
    f = forms(c.get("/todo").text)
    press(c, f["retry", ids["stuck"]])
    assert show(root, ids["stuck"])["comments"][-1]["text"] == "retry" and launched == ["c-demo-2"]
    assert ("retry", ids["stuck"]) not in forms(c.get("/todo").text)
    press(c, f["answer", ids["asking"]], text="green")
    assert show(root, ids["question"])["comments"][-1]["text"] == "green"
    assert dispatched[0][-3:] == ["--action", "revise", ids["question"]]
    assert press(c, f["answer", ids["asking"]], text="blue").status_code == 409 and len(dispatched) == 1
    press(c, f["resume-worker", ids["waiting"]])
    assert not list((root / ".claude" / "dispatch-logs").glob("*.waiting"))


def test_dry_run_changes_nothing(proj, monkeypatch):
    root, ids, _ = proj
    monkeypatch.setenv(ops.ENV, "1")
    c = client(root, Gh("MERGED"))
    got = forms(c.get("/todo").text)
    for cid in ("c-demo-1", "c-demo-2", "c-demo-3"):
        got.update(forms(c.get(f"/campaigns/{cid}").text))
    # an unmerged build gate, for Check merged
    token = next(iter(got.values()))[1]["csrf"]
    for key, (url, data, *rest) in forms(client(root).get("/todo").text).items():
        got[key] = (url, {**data, "csrf": token}, *rest)
    before = files(root)
    for key, f in got.items():
        r = press(c, f, text="words")
        assert r.status_code == 200 and "dry run, nothing changed" in r.text, key
    assert files(root) == before and len({v for v, _ in got}) == 14


def test_forged_requests_do_nothing(proj):
    root, ids, _ = proj
    c = client(root)
    url, data, *_ = forms(c.get("/todo").text)["approve", ids["gate"]]
    before = files(root / "campaigns")
    assert c.post(url, content=urlencode({**data, "csrf": "é"})).status_code == 403
    assert c.post(url, content=b"\xff\xfe").status_code == 403
    assert c.post(url, content=b"a" * 300_000).status_code == 413
    assert c.get(url, follow_redirects=False).status_code == 303
    for host in ("evil.example", "127.0.0.1.evil.example", "[::1]evil", "localhost:x"):
        assert c.post(url, content=urlencode(data), headers={"host": host}).status_code == 400, host
    assert c.get("/todo", headers={"host": "[::1]:99"}).status_code == 200
    for bad in (ids["task"], "../..", "x" * 500):     # not a gate, not an id
        assert c.post(f"/act/approve?ref={bad}", content=urlencode(data)).status_code == 409, bad
    assert show(root, ids["gate"])["status"] == "open" and show(root, ids["task"])["status"] == "open"
    assert files(root / "campaigns") == before


def test_login_on_a_non_loopback_bind(proj):
    root, ids, _ = proj
    cfg = root / ".heliograph" / "dashboard.yaml"
    cfg.write_text("bind: 0.0.0.0:7340\npublic_url: http://home.test:7340\n")
    with pytest.raises(ValueError):
        create_app(root)
    cfg.write_text(cfg.read_text() + "auth:\n  token_file: token\n")
    (root / "token").write_text("\n")
    with pytest.raises(ValueError):
        create_app(root)
    (root / "token").write_text("s3cret\n")
    c = TestClient(create_app(root), base_url="http://home.test:7340")
    assert c.get("/todo").status_code == 401 and c.get("/api/snapshot").status_code == 401
    assert c.post("/act/approve?ref=x").status_code == 401
    assert c.get("/login?t=no", follow_redirects=False).status_code == 401
    r = c.get("/login?t=s3cret", follow_redirects=False)
    assert r.status_code == 303 and "HttpOnly" in r.headers["set-cookie"]
    assert c.get("/todo").status_code == 200


def test_web_and_bot_close_once_and_the_bot_edits(proj, tmp_path):
    root, ids, _ = proj
    gid = ids["gate"]
    bot = Bridge(Recorder(), default_br(root), "owner",
                 tmp_path / "state.json", campaigns_dir=root / "campaigns", meta=root, initiatives=["*"],
                 gh=lambda args, cwd=None: None)
    bot.push_gates()
    c = client(root)
    f = forms(c.get("/todo").text)["approve", gid]
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: press(c, f), range(8)))
    assert codes == [200] + [409] * 7 and len(audit(root)) == 8
    bot.push_gates()
    edits = [text for _, text in bot.ch.edits]
    assert len(edits) == 1 and edits[0].endswith("closed via dashboard: approved")


class Recorder(FileChannel):
    def __init__(self):
        self.n, self.edits = 0, []

    def send(self, text, actions=None, ref=None, force_reply=False):
        self.n += 1
        return str(self.n)

    def edit(self, ref, text, actions=None):
        self.edits.append((ref, text))
        return ref


def test_every_pr_of_a_gate_must_be_merged(proj):
    from campaign import guide
    from dashboard.actions import gate_prs
    url = "https://github.com/o/{}/pull/{}".format
    g = {"description": f"PR {url('a', 1)}", "labels": ["repo:a"]}
    it = guide.Item("gate", "g", "t", [], extra={"pr": "1", "pr_repo": "o/a"})
    assert gate_prs(it, g, url("a", 2)) == [("o/a", "1"), ("o/a", "2")]     # plus the one the campaign recorded
    assert gate_prs(it, {**g, "labels": ["repo:a", "repo:b"]}) == []       # one of two repos has no PR recorded


def test_issue_page_offers_actions_and_hostile_text_is_escaped(proj):
    root, ids, _ = proj
    default_br(root)("update", ids["gate"], "--description", "<script>alert(1)</script>", json=False)
    c = client(root)
    page = c.get(f"/i/{ids['gate']}").text
    assert "<script>alert" not in page and "&lt;script&gt;alert" in page
    assert ("approve", ids["gate"]) in forms(page)
    r = press(c, forms(page)["revise", ids["gate"]], text="<b>no</b> $(touch x); `y`")
    assert "<b>no</b>" not in r.text and not (root / "x").exists()
    assert show(root, ids["gate"])["close_reason"].startswith("revise: <b>no</b> $(touch x); `y`")


def test_cleared_today_names_the_item_and_the_audit_names_the_object(proj):
    root, ids, _ = proj
    c = client(root)
    title = show(root, ids["gate"])["title"]
    after = press(c, forms(c.get("/todo").text)["approve", ids["gate"]]).text
    cleared = after.split("<h2>Cleared today</h2>")[1]
    assert ids["gate"] in cleared and title in cleared
    assert {"time", "verb", "object", "hash", "outcome"} <= set(audit(root)[-1])
    assert audit(root)[-1]["object"] == ids["gate"]


def test_revise_close_reason_says_via_dashboard(proj):
    root, ids, _ = proj
    c = client(root)
    press(c, forms(c.get("/todo").text)["revise", ids["gate"]], text="split it")
    assert show(root, ids["gate"])["close_reason"] == "revise: split it (via dashboard)"
    assert any(x["text"].startswith("[via dashboard] closed") for x in show(root, ids["gate"])["comments"])


def test_check_merged_closes_a_merged_gate_as_the_bot_does(proj):
    root, ids, _ = proj
    gid = ids["build_gate"]
    gh = Gh("OPEN")
    c = client(root, gh)
    f = forms(c.get("/todo").text)["check-merged", gid]
    r = press(c, f)
    assert "still OPEN" in r.text and show(root, gid)["status"] == "open" and not audit(root)[-1]["cleared"]
    gh.state = "MERGED"
    r = press(c, f)
    assert r.status_code == 200 and "is merged; approved" in r.text and "Cleared today" in r.text
    g = show(root, gid)
    assert g["status"] == "closed" and g["close_reason"].startswith("approved: merged PR https://github.com/")
    assert any(x["text"] == "[via dashboard] closed with Check merged" for x in g["comments"])
    assert audit(root)[-1]["verb"] == "check-merged" and audit(root)[-1]["cleared"]
    assert press(c, f).status_code == 409


def test_check_merged_leaves_a_blocked_gate_open(proj):
    root, ids, _ = proj
    gid = ids["build_gate"]
    default_br(root)("dep", "add", gid, ids["task"], json=False)
    c = client(root, Gh("MERGED"))
    r = press(c, forms(c.get("/todo").text)["check-merged", gid])
    assert "nothing was closed" in r.text and show(root, gid)["status"] == "open"


def test_a_running_campaign_can_be_paused_before_it_is_approved(proj):
    root, _, _ = proj
    (root / "campaigns" / "c-demo-1" / "state.json").write_text(
        json.dumps({"status": "running", "pid": os.getpid(), "items": {}}))
    c = client(root)
    press(c, forms(c.get("/campaigns/c-demo-1").text)["pause", "c-demo-1"])
    assert (root / "campaigns" / "c-demo-1" / "PAUSE").exists()


def test_cards_show_child_epics_and_a_feature_charter(proj):
    root, _, _ = proj
    br = default_br(root)

    def make(title, *args):
        return br("create", title, *args)["id"]

    epic = make("Context epic", "--type", "epic")
    make("Child epic of the plan", "--type", "epic", "--parent", epic)
    feature = make("Feature epic", "--type", "epic")
    (root / "designs" / "x").mkdir(parents=True)
    (root / "designs" / "x" / f"{epic}-plan.md").write_text("The walrus plan.\n")
    (root / "features" / feature).mkdir(parents=True)
    (root / "features" / feature / "charter.yaml").write_text("goal: the lighthouse keeper\n")
    plan = make("Approve the plan", "--type", "gate", "--assignee", "owner", "--parent", epic, "--labels", "gate:plan",
                "--description", f"Plan: designs/x/{epic}-plan.md")
    charter = make("Approve the charter", "--type", "gate", "--assignee", "owner", "--parent", feature, "--labels",
                   "gate:charter", "--description", f"Charter: features/{feature}/charter.yaml")
    c = client(root)
    text = c.get(f"/i/{plan}").text
    assert "The walrus plan." in text and "Child epic of the plan" in text
    assert "the lighthouse keeper" in c.get(f"/i/{charter}").text


def test_a_long_text_under_the_limit_is_accepted(proj):
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)["comment", ids["gate"]]
    text = "\U0001F40B" * 10000      # the largest a text of MAX_TEXT characters can be once form-encoded
    assert press(c, f, text=text).status_code == 200
    assert show(root, ids["gate"])["comments"][-1]["text"] == f"[via dashboard] {text}"
    f = forms(c.get("/todo").text)["comment", ids["gate"]]
    assert "longer than 10000 characters" in press(c, f, text="a" * 10001).text


@pytest.mark.parametrize("text", ["<script>alert(1)</script>", "--reason=x", "a\r\nb \"q\" 'r' $(id) `id`", "\u202e\u05d0 \U0001F40B"])
def test_hostile_text_is_recorded_and_shown_safely(proj, text):
    root, ids, _ = proj
    c = client(root)
    r = press(c, forms(c.get("/todo").text)["revise", ids["gate"]], text=text)
    assert r.status_code == 200 and "<script>alert" not in r.text
    assert show(root, ids["gate"])["close_reason"] == "revise: " + text.replace("\r\n", "\n") + " (via dashboard)"


def test_bad_text_fields_change_nothing(proj):
    root, ids, _ = proj
    c = client(root)
    url, data, *_ = forms(c.get("/todo").text)["revise", ids["gate"]]
    for extra in ("", "&text=", "&text=%00%00", "&text=+%0D%0A+"):
        r = c.post(url, content=urlencode(data) + extra)
        assert r.status_code == 200 and "nothing recorded" in r.text, extra
    assert c.post(url, content="&".join(f"a{n}=1" for n in range(50))).status_code == 400
    assert c.post(url, content=urlencode({"h": data["h"], "text": "x"})).status_code == 403
    assert show(root, ids["gate"])["status"] == "open"


def test_approve_and_revise_at_once_close_the_gate_once(proj):
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)
    presses = [(f["approve", ids["gate"]], {}), (f["revise", ids["gate"]], {"text": "no"})] * 4
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda p: press(c, p[0], **p[1]), presses))
    assert codes == [200] + [409] * 7
    log = audit(root)      # every line parses
    assert len(log) == 8 and sum(e["ok"] for e in log) == 1


# -- round 3 findings ---------------------------------------------------------
def park_form(root, verb, ref):
    return forms(client(root).get("/campaigns/c-demo-2").text + client(root).get("/todo").text)[verb, ref]


def set_record(root, ref, **fields):
    f = root / "campaigns" / "c-demo-2" / "state.json"
    st = json.loads(f.read_text())
    st["items"][ref].update(fields)
    f.write_text(json.dumps(st))


@pytest.mark.parametrize("record", [{"seen": {"epic": 0, "task": 0}}, {"parked_at": "2026-01-01T00:00:00Z"}, {}])
def test_a_question_answered_in_telegram_is_refused_on_the_web(proj, record):
    root, ids, _ = proj
    set_record(root, ids["asking"], **record)
    c, gh = client(root), Gh()
    shown_before = forms(c.get("/todo").text)["answer", ids["asking"]]
    default_br(root)("comments", "add", ids["question"], "--actor", "owner", "--message", "blue", json=False)
    r = press(c, shown_before, text="green")
    assert r.status_code == 409 and "this changed" in r.text
    assert [x["text"] for x in show(root, ids["question"])["comments"]] == ["blue"]
    assert ("answer", ids["asking"]) not in forms(c.get("/todo").text)


def test_an_answered_question_stays_answered_the_next_day(proj, monkeypatch):
    root, ids, _ = proj
    set_record(root, ids["asking"], parked_at="2026-01-01T00:00:00Z", seen={"epic": 0, "task": 0})
    sent = []
    monkeypatch.setattr("dashboard.actions.Actions._dispatch", lambda self, argv: sent.append(argv) or "")
    c = client(root)
    form = forms(c.get("/todo").text)["accept-defaults", ids["asking"]]
    assert press(c, form).status_code == 200
    log = root / ".heliograph" / "dashboard-actions.jsonl"
    log.write_text(re.sub(r'"time": "\d{4}-\d\d-\d\d', '"time": "2026-01-02', log.read_text()))
    assert press(c, form).status_code == 409 and len(sent) == 1
    assert len(show(root, ids["question"])["comments"]) == 1


def test_nothing_is_done_when_it_cannot_be_logged(proj):
    root, ids, _ = proj
    c = client(root)
    form = forms(c.get("/todo").text)["approve", ids["gate"]]
    (root / ".heliograph" / "dashboard-actions.jsonl").mkdir(parents=True)
    r = press(c, form)
    assert "nothing was done" in r.text and show(root, ids["gate"])["status"] == "open"


def test_a_body_cut_short_is_not_an_error(proj):
    root, _, _ = proj
    app = create_app(root, gh=Gh())
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/act/approve", "raw_path": b"/act/approve",
             "query_string": b"ref=x", "headers": [(b"host", b"localhost")], "scheme": "http",
             "server": ("127.0.0.1", 7340), "client": ("127.0.0.1", 1), "root_path": "", "http_version": "1.1"}
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 400


def test_the_login_token_is_taken_out_of_the_logged_address(proj):
    root, _, _ = proj
    (root / "tok").write_text("sekret-token\n")
    (root / ".heliograph" / "dashboard.yaml").write_text("bind: 0.0.0.0:7340\nauth:\n  token_file: tok\n")
    app, seen = create_app(root, gh=Gh()), []

    async def outer(scope, receive, send):
        await app(scope, receive, send)
        seen.append(scope.get("query_string"))     # what an access log reads

    for base, status in ((BASE, 303), ("http://evil.example", 400)):
        r = TestClient(outer, base_url=base).get("/login?t=sekret-token", follow_redirects=False)
        assert r.status_code == status
    assert seen == [b"t=hidden", b"t=hidden"]


def test_dry_run_does_not_say_it_was_done(proj, monkeypatch):
    root, ids, _ = proj
    monkeypatch.setenv(ops.ENV, "1")
    c = client(root)
    got = forms(c.get("/todo").text)
    for key in (("approve", ids["gate"]), ("retry", ids["stuck"])):
        r = press(c, got[key])
        assert "dry run, nothing changed" in r.text, key
        assert "Approved." not in r.text and "retry recorded" not in r.text, key


def test_a_redrafted_campaign_is_not_approved_from_the_old_page(proj):
    root, ids, _ = proj
    c = client(root)
    old = forms(c.get("/todo").text)["campaign-approve", "c-demo-1"]
    f = root / "campaigns" / "c-demo-1" / "campaign.yaml"
    f.write_text(f.read_text() + f"- id: {ids['stuck']}\n  epic: {ids['stuck']}\n")
    r = press(c, old)
    assert r.status_code == 409 and "this changed" in r.text
    assert "approved:" not in f.read_text()
    assert "Approved." in press(c, forms(r.text)["campaign-approve", "c-demo-1"]).text


@pytest.mark.parametrize("title", ["Merge the demo (PR #9)", "Merge PRs #1 and #9", "Merge PRs #1, #8, and #9",
                                   "Merge PRs #1 (web), #9", "Merge PRs #1 through #9"])
def test_a_build_gate_naming_a_pr_without_a_url_is_not_approved(proj, title):
    root, ids, _ = proj
    gid, gh = ids["build_gate"], Gh("MERGED")
    default_br(root)("update", gid, "--title", title, json=False)
    c = client(root, gh)
    page = c.get("/todo").text
    assert ("approve", gid) not in forms(page) and "The merge cannot be checked" in page
    # Approve carries the same hash as the gate's other buttons: a forged Approve press reaches the merge check
    r = press(c, (f"/act/approve?ref={gid}", forms(page)["revise", gid][1]))
    assert "not approved" in r.text and show(root, gid)["status"] == "open"


def test_start_is_not_offered_for_a_campaign_edited_after_approval(proj):
    root, ids, launched = proj
    (root / "campaigns" / "c-demo-3" / "PAUSE").unlink()
    c = client(root)
    old = forms(c.get("/campaigns/c-demo-3").text)["start", "c-demo-3"]
    f = root / "campaigns" / "c-demo-3" / "campaign.yaml"
    f.write_text(f.read_text().replace("items:\n", f"items:\n- id: {ids['epic']}\n  epic: {ids['epic']}\n"))
    r = press(c, old)
    assert r.status_code == 409 and launched == []
    for page in (r.text, c.get("/campaigns/c-demo-3").text):
        assert ("start", "c-demo-3") not in forms(page)
        assert "items changed since this campaign was approved" in page


@pytest.mark.parametrize("text", ["", "# only a comment\n", "id: c-demo-9\nitems:\n- hours: 1\n", "items: [\n"])
def test_one_broken_campaign_does_not_empty_todo(proj, text):
    root, ids, _ = proj
    bad = root / "campaigns" / "c-demo-9"
    bad.mkdir()
    (bad / "campaign.yaml").write_text(text)
    c = client(root)
    page = c.get("/todo").text
    got = forms(page)
    assert ("approve", ids["gate"]) in got and ("retry", ids["stuck"]) in got
    assert "c-demo-9</a>: this campaign cannot be read" in page
    assert c.get("/campaigns/c-demo-9").status_code == 200
    assert "retry recorded" in press(c, got["retry", ids["stuck"]]).text


def test_forged_requests_change_nothing_and_get_an_answer(proj):
    root, ids, launched = proj
    c = client(root)
    token = forms(c.get("/todo").text)["approve", ids["gate"]][1]["csrf"]
    before = files(root)
    for verb in ("approve", "start", "retry", "answer", "resume-worker", "nope", "%00"):
        for ref in (ids["gate"], "..", "%00", "%ed%a0%80", "a" * 500, "c-demo-1/../c-demo-2"):
            for body in (b"", b"csrf=x", b"csrf=%ff", b"\xff\xfe\x00", b"&" * 100):
                r = c.post(f"/act/{verb}?ref={ref}&back=i:{ref}", content=body)
                assert r.status_code in (400, 403, 404), (verb, ref, body, r.status_code)
    for extra in ({"headers": {"host": "[::1"}}, {"headers": {"host": "evil.example"}}):
        assert c.get("/todo", **extra).status_code == 400
    assert files(root) == before
    # with the token but a made-up hash or object: recorded in the log, nothing else
    for verb, ref in (("approve", ".."), ("start", "a" * 200), ("retry", "zzz"), ("resume-worker", "%00")):
        r = press(c, (f"/act/{verb}?ref={ref}&back=c:{ref}", {"csrf": token, "h": "deadbeef"}), text="x")
        assert r.status_code in (200, 409), (verb, ref)
    after = files(root)
    assert {k for k in after if after[k] != before.get(k)} == {str(root / ".heliograph" / "dashboard-actions.jsonl")}
    assert launched == []


# -- QA round 4 -------------------------------------------------------------
def bot_for(root, tmp_path, runs):
    class Keeper(Recorder):
        def __init__(self):
            super().__init__()
            self.sent, self.acks = [], []

        def send(self, text, actions=None, ref=None, force_reply=False):
            self.sent.append((text, actions or []))
            return super().send(text)

        def ack(self, reply, text=""):
            self.acks.append(text)

    return Bridge(Keeper(), default_br(root), "owner", tmp_path / "state.json", campaigns_dir=root / "campaigns",
                  meta=root, initiatives=["*"], gh=lambda args, cwd=None: None, run=lambda a: runs.append(a) or "",
                  launch=lambda cid: None)


@pytest.mark.parametrize("web,old", [("accept-defaults", "K"), ("answer", "K"), ("answer", "W"), ("retry", "D")])
def test_a_stopped_item_settled_on_the_web_is_refused_by_the_old_telegram_button(proj, tmp_path, monkeypatch, web, old):
    from channels.base import Reply
    from dashboard import actions as dact
    root, ids, _ = proj
    dispatched, runs = [], []
    monkeypatch.setattr(dact.Actions, "_dispatch", lambda self, argv: dispatched.append(argv) or "")
    bot = bot_for(root, tmp_path, runs)
    ref, issue = ((ids["stuck"], ids["stuck"]) if web == "retry" else (ids["asking"], ids["question"]))
    payload = f"g:{ref}:{old}:{opcamp.item_hash(root / 'campaigns', ref, old)}"
    c = client(root)
    assert press(c, forms(c.get('/campaigns/c-demo-2').text)[web, ref], **({"text": "blue"} if web == "answer" else {})).status_code == 200
    before = [x["text"] for x in show(root, issue)["comments"]]
    bot.handle(Reply("action", payload, ref="1"))
    assert [x["text"] for x in show(root, issue)["comments"]] == before and not runs
    assert not bot.state["prompts"] and "Nothing was recorded" in bot.ch.sent[-1][0]


def test_a_telegram_answer_typed_after_the_web_answer_is_refused(proj, tmp_path, monkeypatch):
    from channels.base import Reply
    from dashboard import actions as dact
    root, ids, _ = proj
    runs = []
    monkeypatch.setattr(dact.Actions, "_dispatch", lambda self, argv: "")
    bot = bot_for(root, tmp_path, runs)
    ref = ids["asking"]
    bot.handle(Reply("action", f"g:{ref}:W:{opcamp.item_hash(root / 'campaigns', ref, 'W')}", ref="1"))
    (prompt,) = bot.state["prompts"]
    c = client(root)
    press(c, forms(c.get("/campaigns/c-demo-2").text)["answer", ref], text="blue")
    bot.handle(Reply("text", "green", ref=prompt))
    assert [x["text"] for x in show(root, ids["question"])["comments"]] == ["blue"] and not runs


def test_an_answer_the_campaign_would_ignore_is_refused(proj):
    root, ids, _ = proj
    c = client(root)
    r = press(c, forms(c.get("/campaigns/c-demo-2").text)["answer", ids["asking"]], text="campaign colours: use blue")
    assert "nothing recorded" in r.text and not show(root, ids["question"]).get("comments")


def test_the_newest_comment_and_the_whole_plan_are_on_the_card(proj):
    root, ids, _ = proj
    br = default_br(root)
    plan = "a long line of the plan\n" * 800 + "THE LAST LINE"
    br("update", ids["gate"], "--description", "## What's being approved\n\nShip the thing.\n\n" + plan, json=False)
    for text in ("early " * 800, "later " * 800, "STOP: do not approve"):
        br("comments", "add", ids["gate"], "--actor", "owner", "--message", text, json=False)
    page = client(root).get("/todo").text
    assert "STOP: do not approve" in page and "THE LAST LINE" in page and "(cut;" not in page
    assert "<p>Ship the thing.</p>" in page and "<p>## What" not in page


def test_a_parked_card_reads_the_question_with_its_hash(proj):
    from dashboard.app import create_app as app_  # noqa: F401 - same module the client uses
    from dashboard.actions import Actions
    from dashboard.cards import Builder
    root, ids, _ = proj
    set_record(root, ids["asking"], reason="QUESTION: round or square?")

    class View:     # what a page holds: an issue list and dispatches, and a Todo item read earlier
        class p:
            br = default_br(root)
        issues, runs, camps = {}, {}, {}

        def row(self, i):
            return i

    old = {"ref": ids["asking"], "kind": "parked", "title": "t", "meaning": "old", "question": "blue or green?",
           "steps": ["The agent asks:\nblue or green?"]}
    card = Builder(View(), Actions(root, gh=Gh())).card(old)
    assert card["buttons"] and "blue or green" not in str(card) and "round or square?" in str(card["blocks"])


def test_check_merged_and_links_cover_every_pr(proj):
    root, ids, _ = proj
    gid = ids["build_gate"]
    default_br(root)("update", gid, "--description", "PR https://github.com/example/demo/pull/1 and "
                     "https://github.com/example/lib/pull/2", json=False)
    c = client(root, Gh("MERGED"))
    page = c.get("/todo").text
    assert "Open PR #1 (example/demo)" in page and "Open PR #2 (example/lib)" in page
    r = press(c, forms(page)["check-merged", gid])
    assert "PR #1 is merged, PR #2 is merged; approved" in r.text
    reason = show(root, gid)["close_reason"]
    assert "example/demo/pull/1" in reason and "example/lib/pull/2" in reason


def test_the_bot_says_a_web_revision_came_from_the_dashboard(proj, tmp_path):
    root, ids, _ = proj
    bot = bot_for(root, tmp_path, [])
    bot.push_gates()
    c = client(root)
    press(c, forms(c.get("/todo").text)["revise", ids["gate"]], text="add tests")
    bot.push_gates()
    assert bot.ch.edits[-1][1].endswith("closed via dashboard: sent back for revision")


def test_an_item_stopped_again_with_the_same_words_refuses_the_old_button(proj):
    root, ids, _ = proj
    c = client(root)
    old = forms(c.get("/todo").text)["retry", ids["stuck"]]
    set_record(root, ids["stuck"], parked_at="2030-01-01T00:00:00+00:00", summary="it failed again")
    assert press(c, old).status_code == 409


def test_retry_in_a_paused_campaign_says_it_waits(proj):
    root, ids, _ = proj
    (root / "campaigns" / "c-demo-2" / "PAUSE").write_text("x\n")
    c = client(root)
    r = press(c, forms(c.get("/todo").text)["retry", ids["stuck"]])
    assert "until the paused campaign is resumed" in r.text and "within a minute" not in r.text


def test_a_command_usage_message_is_not_shown_as_a_claude_usage_stop(proj):
    root, ids, _ = proj
    set_record(root, ids["stuck"], kind="other", reason="br create: error: unexpected argument '--design' found\n\n"
               "Usage: br create [OPTIONS] [TITLE]\n\nFor more information, try '--help'.")
    page = client(root).get("/todo").text
    assert "error: unexpected argument" in page and "usage ceiling" not in page
    assert ": For more information" not in page


def test_a_gh_that_times_out_is_not_asked_again_for_a_while():
    now, calls = [0.0], []

    def hangs(args, cwd=None):
        calls.append(args)
        now[0] += ghview.TIMEOUT_S

    gh = ghview.ViewGh(hangs, lambda: now[0])
    for n in range(9):
        assert gh(["pr", "view", str(n)]) is None
    gh.forget()                       # a press
    assert gh(["pr", "view", "1"]) is None and len(calls) == 1
    now[0] += ghview.DOWN_S + 1
    gh(["pr", "view", "1"])
    assert len(calls) == 2


def test_a_gh_answer_is_reused_until_a_press():
    calls = []
    gh = ghview.ViewGh(lambda args, cwd=None: calls.append(args) or "{}")
    gh(["pr", "view", "1"])
    gh(["pr", "view", "1"])
    assert len(calls) == 1
    gh.forget()
    gh(["pr", "view", "1"])
    assert len(calls) == 2


@pytest.mark.parametrize("rel,label,verb", [("designs/x/{epic}-plan.md", "gate:plan", "approve"),
                                            ("features/{epic}/charter.yaml", "gate:charter", "approve"),
                                            ("designs/x/{epic}-plan.md", "gate:plan", "revise")])
def test_a_document_changed_after_it_was_shown_is_refused(proj, rel, label, verb):
    root, _, _ = proj
    br = default_br(root)
    epic = br("create", "Doc epic", "--type", "epic")["id"]
    rel = rel.format(epic=epic)
    doc = root / rel
    doc.parent.mkdir(parents=True)
    doc.write_text("the first version\n")
    gid = br("create", "Approve it", "--type", "gate", "--assignee", "owner", "--parent", epic, "--labels", label,
             "--description", f"Read {rel}")["id"]
    c = client(root)
    page = c.get(f"/i/{gid}").text
    assert "the first version" in page
    doc.write_text("the second version\n")
    r = press(c, forms(page)[verb, gid], text="no")
    assert r.status_code == 409 and "this changed" in r.text and "the second version" in r.text
    assert show(root, gid)["status"] == "open"
    assert press(c, forms(c.get(f"/i/{gid}").text)[verb, gid], text="yes").status_code == 200
    assert show(root, gid)["status"] == "closed"


def test_a_child_epic_added_after_the_plan_was_shown_is_refused(proj):
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)["approve", ids["gate"]]
    default_br(root)("create", "A late child", "--type", "epic", "--parent", ids["epic"])
    assert press(c, f).status_code == 409 and show(root, ids["gate"])["status"] == "open"


@pytest.mark.parametrize("cid,verb", [("c-demo-2", "stop"), ("c-demo-1", "start")])
def test_start_and_stop_appear_under_cleared_today(proj, cid, verb):
    root, _, _ = proj
    c = client(root)
    if verb == "start":
        press(c, forms(c.get(f"/campaigns/{cid}").text)["campaign-approve", cid])
    press(c, forms(c.get(f"/campaigns/{cid}").text)[verb, cid])
    cleared = re.sub(r"<[^>]+>", "", c.get("/todo").text.split("Cleared today")[1])
    assert f"{LABELS[verb]} {cid}" in cleared


def campaign_status(root, status, cid="c-demo-2", **more):
    f = root / "campaigns" / cid / "state.json"
    old = json.loads(f.read_text()) if f.exists() else {"items": {}}
    f.write_text(json.dumps({**old, "status": status, **more}))


def test_a_finished_campaign_offers_no_retry_or_answer(proj):
    root, ids, _ = proj
    c = client(root)
    old = forms(c.get("/todo").text)["retry", ids["stuck"]]
    campaign_status(root, "done")
    page = c.get("/todo").text
    got = forms(page)
    for ref in (ids["stuck"], ids["asking"]):
        assert ("drop", ref) in got
        assert not [v for v, r in got if r == ref and v != "drop"]
    assert "no runner will retry this" in page and "retry_parked: true" in page
    assert press(c, old).status_code == 409
    r = press(c, got["drop", ids["stuck"]])
    assert "It leaves the list." in r.text and "within a minute" not in r.text


def test_retry_in_a_halted_campaign_says_how_to_run_it(proj):
    root, ids, _ = proj
    campaign_status(root, "halted", halted={"reason": "usage"})
    c = client(root)
    r = press(c, forms(c.get("/todo").text)["retry", ids["stuck"]])
    assert "campaign run c-demo-2" in re.sub(r"<[^>]+>", "", r.text) and "within a minute" not in r.text


def test_check_merged_in_a_dry_run_changes_nothing(proj, monkeypatch):
    root, ids, _ = proj
    monkeypatch.setenv(ops.ENV, "1")
    gid = ids["build_gate"]
    c = client(root, Gh("MERGED"))
    r = press(c, forms(c.get("/todo").text)["check-merged", gid])
    assert "dry run, nothing changed" in r.text and "is merged" in r.text
    assert show(root, gid)["status"] == "open" and not audit(root)
    said = shown_text(r)
    assert "would be approved" in said and "; approved" not in said


def shown_text(r):
    return unescape(re.sub(r"<[^>]+>", "", r.text.split('<div class=outcome>')[1].split("</div>")[0]))


def test_resume_is_cleared_offers_start_and_shows_no_command(proj):
    root, _, _ = proj
    c = client(root)
    r = press(c, forms(c.get("/campaigns/c-demo-3").text)["resume", "c-demo-3"])
    top = r.text.split('<div class=outcome>')[1].split("</div>")[0]
    assert ("start", "c-demo-3") in forms(top) and "campaign resume c-demo-3" not in top and str(root) not in top
    cleared = re.sub(r"<[^>]+>", "", c.get("/todo").text.split("Cleared today")[1])
    assert "Resume c-demo-3" in cleared and "campaign resume c-demo-3" not in cleared


@pytest.mark.parametrize("verb", ["resume", "stop"])
def test_an_old_button_is_refused_after_resume_and_a_new_pause(proj, verb):
    root, _, _ = proj
    c = client(root)
    old = forms(c.get("/campaigns/c-demo-3").text)[verb, "c-demo-3"]
    run = default_run(root)
    run(["campaign", "resume", "c-demo-3"])
    (root / "campaigns" / "c-demo-3" / "PAUSE").write_text("a newer reason\n")
    assert press(c, old).status_code == 409
    assert (root / "campaigns" / "c-demo-3" / "PAUSE").read_text() == "a newer reason\n"


def test_an_old_pause_is_refused_after_a_pause_and_resume(proj):
    root, _, _ = proj
    c = client(root)
    old = forms(c.get("/campaigns/c-demo-2").text)["pause", "c-demo-2"]
    run = default_run(root)
    run(["campaign", "pause", "c-demo-2"])
    run(["campaign", "resume", "c-demo-2"])
    assert press(c, old).status_code == 409 and not (root / "campaigns" / "c-demo-2" / "PAUSE").exists()


@pytest.mark.parametrize("verb,ref", [("drop", "stuck"), ("accept-defaults", "asking"), ("answer", "asking")])
def test_a_halted_campaign_promises_no_pickup(proj, monkeypatch, verb, ref):
    root, ids, _ = proj
    from dashboard.actions import Actions
    monkeypatch.setattr(Actions, "_dispatch", lambda self, argv: "")
    campaign_status(root, "halted", halted={"reason": "3 failures in a row"})
    c = client(root)
    said = shown_text(press(c, forms(c.get("/todo").text)[verb, ids[ref]], text="blue"))
    assert "campaign run c-demo-2" in said and "within a minute" not in said and "resumes this item" not in said


@pytest.mark.parametrize("verb", ["approve", "revise"])
def test_a_gate_of_a_paused_campaign_says_it_waits(proj, verb):
    root, ids, _ = proj
    (root / "campaigns" / "c-demo-1" / "PAUSE").write_text("x\n")
    c = client(root)
    said = shown_text(press(c, forms(c.get(f"/i/{ids['gate']}").text)[verb, ids["gate"]], text="more"))
    assert "until the paused campaign is resumed" in said
    assert "carries on" not in said and "picks it up" not in said


def test_the_bot_checks_the_same_prs_as_the_page(proj, tmp_path):
    from channels.base import Reply
    root, ids, _ = proj
    gid = ids["build_gate"]
    url = "https://github.com/o/r/pull/{}".format
    default_br(root)("update", gid, "--description", f"PR {url(1)}\nPR {url(2)}", json=False)
    asked = []

    def gh(args, cwd=None):
        asked.append(args[2])
        return json.dumps({"state": "OPEN" if args[2] == "1" else "MERGED", "mergeable": "MERGEABLE", "url": "u"})
    bot = bot_for(root, tmp_path, [])
    bot.gh = gh
    g = show(root, gid)
    bot.handle(Reply("action", f"g:{gid}:a:{opgates.gate_hash(g)}", ref="1"))
    assert show(root, gid)["status"] == "open" and "1" in asked
    assert any("PR #1 is still OPEN" in text for text, *_ in bot.ch.sent)
    assert ("approve", gid) not in forms(client(root, gh).get("/todo").text)


def test_a_br_failure_on_the_press_is_not_called_a_change(proj, monkeypatch):
    from dashboard import actions as dact
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)["approve", ids["gate"]]

    def broken(self):
        def br(*args, **kw):
            raise RuntimeError("br show failed: database is locked")
        return br
    monkeypatch.setattr(dact.Actions, "br", broken)
    r = press(c, f)
    assert r.status_code != 409 and "this changed" not in r.text and "database is locked" in r.text
    assert show(root, ids["gate"])["status"] == "open"


def test_a_press_on_a_deleted_issue_is_a_change(proj):
    root, ids, _ = proj
    c = client(root)
    url, data, *rest = forms(c.get("/todo").text)["approve", ids["gate"]]
    gone = "pl-nosuch"
    r = press(c, (url.replace(ids["gate"], gone), {**data, **({"ref": gone} if "ref" in data else {})}, *rest))
    assert r.status_code == 409 and "this changed" in r.text


def test_the_bot_says_a_web_check_merged_came_from_the_dashboard(proj, tmp_path):
    root, ids, _ = proj
    bot = bot_for(root, tmp_path, [])
    bot.gh = Gh("OPEN")
    bot.push_gates()
    c = client(root, Gh("MERGED"))
    press(c, forms(c.get("/todo").text)["check-merged", ids["build_gate"]])
    bot.push_gates()
    assert bot.ch.edits[-1][1].endswith("closed via dashboard: approved")


def stopped_cards(page):
    """Refs of the parked cards in the lists above Cleared today."""
    return set(re.findall(r"<p>(?:<a [^>]*>)?([\w.-]+)(?:</a>)? \[parked\]", page.split("<h2>Cleared today</h2>")[0]))


def badge(page):
    return int(re.search(r'href="/todo">Todo <b>(\d+)</b>', page)[1])


@pytest.mark.parametrize("verb,who,extra", [("retry", "stuck", {}), ("drop", "stuck", {}), ("drop", "asking", {}),
                                            ("answer", "asking", {"text": "green"}), ("accept-defaults", "asking", {})])
def test_a_stopped_card_leaves_the_list_and_the_count_after_the_press(proj, monkeypatch, verb, who, extra):
    root, ids, _ = proj
    from dashboard.actions import Actions
    monkeypatch.setattr(Actions, "_dispatch", lambda self, argv: "")
    c = client(root)
    before = c.get("/todo").text
    ref = ids[who]
    assert ref in stopped_cards(before)
    r = press(c, forms(before)[verb, ref], **extra)
    for page in (r.text, c.get("/todo").text):
        assert ref not in stopped_cards(page) and ref in page.split("<h2>Cleared today</h2>")[1]
        assert badge(page) == badge(before) - 1
    assert badge(c.get("/campaigns/c-demo-2").text) == badge(before) - 1
    # the campaign ran it again and it stopped anew: it is waiting on the owner again
    f = root / "campaigns" / "c-demo-2" / "state.json"
    st = json.loads(f.read_text())
    st["items"][ref].update(parked_at="2027-01-01T00:00:00Z", reason="stopped anew")
    f.write_text(json.dumps(st))
    assert ref in stopped_cards(c.get("/todo").text)


def test_drop_on_a_finished_campaign_takes_it_off_the_list_for_good(proj):
    root, ids, _ = proj
    campaign_status(root, "done")
    c = client(root)
    ref = ids["stuck"]
    r = press(c, forms(c.get("/todo").text)["drop", ref])
    assert r.status_code == 200 and "It leaves the list." in r.text
    assert ref not in [t["ref"] for t in c.get("/api/todo").json()]
    log_file = root / ".heliograph" / "dashboard-actions.jsonl"      # the next day
    log_file.write_text(re.sub(r'"time": "\d{4}-\d\d-\d\d', '"time": "2000-01-01', log_file.read_text()))
    page = client(root).get("/todo").text
    assert ref not in stopped_cards(page) and ids["asking"] in page


@pytest.mark.parametrize("blocked", [False, True])
def test_a_failed_close_on_revise_is_not_called_blocked(proj, monkeypatch, blocked):
    root, ids, _ = proj
    c, gid = client(root), ids["gate"]
    if blocked:
        default_br(root)("dep", "add", gid, ids["task"], json=False)
    f = forms(c.get("/todo").text)["revise", gid]

    def close(br, gid, reason):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(opgates, "close", close)
    r = press(c, f, text="smaller")
    g = show(root, gid)
    assert g["status"] == "open" and any(x["text"] == "revise: smaller (via dashboard)" for x in g["comments"])
    if blocked:
        assert "blocked gate stays open" in r.text
        return
    assert "br could not close the gate" in r.text and "database is locked" in r.text
    assert "blocked gate" not in r.text and "sent back for revision" not in r.text
    assert [(e["verb"], e["ok"]) for e in audit(root)] == [("revise", False)]


@pytest.mark.parametrize("how", ["child epic", "awaited", "recorded"])
def test_a_gate_card_names_the_campaign_it_belongs_to(proj, how):
    root, ids, _ = proj
    br = default_br(root)
    if how == "child epic":
        parent = br("create", "Demo child", "--type", "epic", "--parent", ids["epic"], "--labels", "initiative:demo")["id"]
    else:     # an epic no campaign holds; only the campaign's state names the gate
        parent = br("create", "Demo elsewhere", "--type", "epic", "--labels", "initiative:demo")["id"]
    gid = br("create", "Approve this too", "--type", "gate", "--assignee", "owner", "--parent", parent,
             "--labels", "initiative:demo,gate:plan")["id"]
    if how == "awaited":
        campaign_status(root, "waiting", cid="c-demo-1", awaited=[{"gate": gid}])
    elif how == "recorded":
        campaign_status(root, "waiting", cid="c-demo-1", items={ids["epic"]: {"artifacts": [f"gate:{gid}"]}})
    page = client(root).get(f"/i/{gid}").text
    assert "Campaign: c-demo-1" in unescape(re.sub(r"<[^>]+>", "", page))


@pytest.mark.parametrize("label,title", [("gate:charter", "Approve series change — demo"),
                                         ("gate:charter", "Approve the feature charter")])
def test_a_charter_gate_without_its_files_says_so(proj, label, title):
    root, _, _ = proj
    br = default_br(root)
    gid = br("create", title, "--type", "gate", "--assignee", "owner", "--labels", f"initiative:demo,{label}",
             "--description", "Feature charter in features/nothing/.\nSeries directory: /nonexistent/series")["id"]
    page = unescape(client(root).get(f"/i/{gid}").text)
    assert "were not found on this machine" in page


@pytest.mark.parametrize("halted", [True, False])
def test_resume_of_a_campaign_halted_by_itself_says_to_start_it(proj, halted):
    root, _, _ = proj
    if halted:
        campaign_status(root, "halted", cid="c-demo-3", halted={"reason": "3 failures in a row"})
    c = client(root)
    said = shown_text(press(c, forms(c.get("/campaigns/c-demo-3").text)["resume", "c-demo-3"]))
    if halted:
        assert "tick" not in said and "nothing restarts it by itself" in said and "Start campaign" in said
    else:
        assert "next tick continues it" in said


def test_a_child_epic_labelled_for_the_plan_is_listed_and_hashed(proj):
    root, ids, _ = proj
    c = client(root)
    f = forms(c.get("/todo").text)["approve", ids["gate"]]
    default_br(root)("create", "A labelled child", "--type", "epic", "--labels", f"plan:{ids['epic']}")
    assert "A labelled child" in c.get(f"/i/{ids['gate']}").text
    assert press(c, f).status_code == 409 and show(root, ids["gate"])["status"] == "open"


def test_the_page_of_a_waiting_workers_task_offers_resume(proj):
    root, ids, _ = proj
    c = client(root)
    task = ids["question"]
    # as dispatch.sh leaves it: the meta file names the task of the waiting dispatch
    (root / ".claude" / "dispatch-logs" / f"{ids['waiting']}-brave-otter-{task}.meta.json").write_text(
        json.dumps({"dispatch_id": ids["waiting"], "worker": "brave-otter", "task_id": task}))
    r = press(c, forms(c.get(f"/i/{task}").text)["resume-worker", ids["waiting"]])
    assert r.status_code == 200 and not list((root / ".claude" / "dispatch-logs").glob("*.waiting"))


def test_approving_a_stopped_draft_says_to_resume_it_first(proj):
    root, _, _ = proj
    c = client(root)
    press(c, forms(c.get("/campaigns/c-demo-1").text)["stop", "c-demo-1"])
    r = press(c, forms(c.get("/campaigns/c-demo-1").text)["campaign-approve", "c-demo-1"])
    assert "resume it first" in shown_text(r) and "Next: start it" not in shown_text(r)
    found = forms(r.text)
    assert ("resume", "c-demo-1") in found and ("start", "c-demo-1") not in found
