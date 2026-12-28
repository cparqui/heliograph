import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import pytest

pytest.importorskip("fastapi")
HERE = Path(__file__).resolve().parent
LIB = HERE.parents[1] / "heliograph" / "lib"
sys.path[:0] = [str(LIB), str(HERE)]

from fastapi.testclient import TestClient  # noqa: E402

from dashboard.app import create_app, find_ids  # noqa: E402
from dashboard.model import Project  # noqa: E402
from seed_project import seed  # noqa: E402


@pytest.fixture(scope="module")
def proj(tmp_path_factory):
    root = tmp_path_factory.mktemp("p")
    return root, seed(root), TestClient(create_app(root), base_url="http://127.0.0.1:7340")


def files(root):
    return {str(f): f.read_bytes() for f in root.rglob("*") if f.is_file() and ".git" not in f.parts and ".db" not in f.name}


def test_pages_links_readonly(proj):
    root, ids, c = proj
    before = files(root)
    for url in ("/todo", "/campaigns", "/epics", "/search?q=demo", f"/beads/{ids['task']}", f"/beads/{ids['task']}.json",
                "/campaigns/c-demo-1", "/agents/brave-otter", f"/dispatches/{ids['dispatch']}"):
        assert c.get(url).status_code == 200, url
    assert "Demo &lt;epic&gt;" in c.get("/epics").text
    assert f'href="/i/{ids["epic"]}"' in c.get("/campaigns/c-demo-1").text
    assert c.get("/beads/nope").status_code == 404
    assert c.post("/todo").status_code == 405
    assert files(root) == before


def test_todo_matches_cli(proj):
    root, ids, c = proj
    env = {**os.environ, "PYTHONPATH": str(LIB), "HELIOGRAPH_META_REPO": str(root)}
    out = subprocess.run([sys.executable, "-m", "campaign", "todo", "--json"], cwd=root, env=env, capture_output=True,
                         text=True, check=True).stdout
    got = c.get("/api/todo").json()
    assert got == json.loads(out)
    assert any(t["ref"] == ids["gate"] for t in got)


def test_broken_files_and_dry_banner(proj, monkeypatch):
    root, _, c = proj
    (root / "campaigns" / "c-demo-1" / "state.json").write_text("{nope")
    monkeypatch.setenv("HELIOGRAPH_DRY_RUN", "1")
    r = c.get("/campaigns")
    assert r.status_code == 200 and "DRY RUN" in r.text


def test_link_resolver_and_extra_pages(proj):
    root, ids, c = proj
    known = {"brave-otter", "pl-a", ids["dispatch"]}
    tok = f"{ids['dispatch']}-brave-otter-pl-a.meta.json"
    assert [tok[a:b] for a, b in find_ids(tok, known)] == [ids["dispatch"], "brave-otter", "pl-a"]
    assert find_ids("pl-a.3", known) == []   # an unknown child is not its parent
    assert c.get("/api/snapshot").status_code == 200
    assert c.get("/htmx.min.js").status_code == 200
    assert c.get(f"/i/{ids['epic']}").status_code == 200
    mark = root / ".claude" / "dispatch-logs" / f"{ids['dispatch']}-brave-otter-{ids['task']}.result.waiting"
    mark.write_text("")
    try:
        item = c.get("/api/todo").json()[-1]
        assert (item["kind"], item["ref"]) == ("waiting", ids["dispatch"])
        assert f'href="/dispatches/{ids["dispatch"]}"' in c.get("/todo").text
    finally:
        mark.unlink()


def test_bad_items_do_not_take_pages_down(proj):
    root, _, c = proj
    f = root / "campaigns" / "c-demo-1" / "campaign.yaml"
    old = f.read_text()
    f.write_text("items: 5\n")
    try:
        assert c.get("/campaigns").status_code == 200
        assert c.get("/campaigns/c-demo-1").status_code == 200
    finally:
        f.write_text(old)


@pytest.fixture
def fresh_proj(tmp_path):
    ids = seed(tmp_path / "p")
    return tmp_path / "p", ids, TestClient(create_app(tmp_path / "p"), base_url="http://127.0.0.1:7340")


def br(root, *args):
    return subprocess.run(["br", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def test_a5_ids_after_escapes_and_in_nested_data_are_linked(fresh_proj):
    root, ids, c = fresh_proj
    task, link = ids["task"], f'href="/i/{ids["task"]}"'
    br(root, "comments", "add", task, "--actor", "w", "--message", f"first\\n{task} literal")
    camp = root / "campaigns" / "c-demo-1"
    with (camp / "campaign.yaml").open("a") as f:
        f.write(f"notes:\n- |\n  see\n  {task}\n")
    (camp / "decisions.jsonl").write_text(json.dumps({"why": f"see\n{task}"}) + "\nnot json\n")
    assert f"\\n<a {link}>{task}</a> literal" in c.get(f"/beads/{task}").text
    page = c.get("/campaigns/c-demo-1").text
    assert page.count(link) == 2 and f"n{task}" not in page and "not json" in page


def test_a5_dispatch_without_meta_has_a_page(fresh_proj):
    root, _, c = fresh_proj
    did = "2026-02-02T000000Z-beef"
    (root / ".claude" / "dispatch-logs" / f"{did}-brave-otter-x.result.waiting").write_text("")
    assert f'href="/dispatches/{did}"' in c.get("/todo").text
    assert c.get(f"/dispatches/{did}").status_code == 200


def test_a3_a6_pulled_issues_show_up_without_writing_the_project(fresh_proj, tmp_path):
    root, ids, c = fresh_proj
    c.get("/todo")   # the dashboard has read the old state
    other = tmp_path / "other"
    shutil.copytree(root, other)
    gate = json.loads(br(other, "create", "Pulled gate", "--type", "gate", "--assignee", "owner", "--parent",
                         ids["epic"], "--labels", "initiative:demo,gate:plan", "--json"))["id"]
    epic = json.loads(br(other, "create", "Pulled epic", "--type", "epic", "--json"))["id"]
    br(other, "update", epic, "--status", "deferred")
    shutil.copy(other / ".beads" / "issues.jsonl", root / ".beads" / "issues.jsonl")   # what a pull does
    before = files(root / ".beads"), (root / ".beads" / "beads.db").read_bytes()
    assert any(t["ref"] == gate for t in c.get("/api/todo").json())
    assert f'href="/i/{epic}"' in c.get("/epics").text
    assert f'href="/i/{epic}"' in c.get("/search?q=pulled+epic").text
    assert (files(root / ".beads"), (root / ".beads" / "beads.db").read_bytes()) == before


def test_long_separator_runs_are_fast():
    token = "tests." + "." * 48000 + "a." * 24000 + "pl-a"
    start = time.monotonic()
    assert [token[a:b] for a, b in find_ids(token, {"pl-a"})] == ["pl-a"]
    assert time.monotonic() - start < 2


def test_a9_every_link_and_asset_answers(proj):
    _, _, c = proj
    seen, todo = set(), ["/todo", "/campaigns", "/epics", "/issues", "/search", "/favicon.ico"]
    while todo:
        url = todo.pop()
        if url in seen:
            continue
        seen.add(url)
        r = c.get(url)
        assert r.status_code < 400, url
        todo += re.findall(r'''(?:href|src|action)=["']?(/[^"' >]*)''', r.text)
    assert "/style.css" in seen and "/htmx.min.js" in seen


def test_a5_dispatch_id_quoted_in_a_comment_is_linked(fresh_proj):
    root, ids, c = fresh_proj
    did = "2026-03-03T000000Z-cafe"   # no log files left
    br(root, "comments", "add", ids["task"], "--actor", "w", "--message", f"dispatch_id={did}.")
    assert f'href="/dispatches/{did}"' in c.get(f"/beads/{ids['task']}").text
    page = c.get(f"/dispatches/{did}")
    assert page.status_code == 200 and f'href="/i/{ids["task"]}"' in page.text
    assert c.get("/dispatches/2026-03-03T000000Z-0000").status_code == 404


def test_a9_navigation_is_plain_page_loads(proj):
    _, _, c = proj
    assert "hx-boost" not in c.get("/todo").text


def test_r03_campaign_counts_gates_under_its_epics_once(fresh_proj):
    root, ids, c = fresh_proj
    camp = root / "campaigns" / "c-demo-1"
    (camp / "state.json").write_text('{"status": "running"}')
    with (camp / "campaign.yaml").open("a") as f:   # a second node of the same epic
        f.write(f"- id: {ids['epic']}#gate\n  epic: {ids['epic']}\n")
    assert [t["ref"] for t in c.get("/api/todo").json()] == [ids["gate"]]
    page = c.get("/campaigns").text
    assert "epics 0/1 done, waiting on you: 1" in page


def test_a6_search_matches_descriptions(fresh_proj):
    root, ids, c = fresh_proj
    br(root, "update", ids["task"], "--description", "mentions a zebrafish")
    assert f'href="/i/{ids["task"]}"' in c.get("/search?q=zebrafish").text


def test_a5_a6_run_epic_records_are_campaigns_with_pages(fresh_proj):
    root, ids, c = fresh_proj
    cid = f"epic-{ids['epic']}"
    (root / "campaigns" / cid).mkdir()
    (root / "campaigns" / cid / "decisions.jsonl").write_text('{"summary": "ran in the foreground"}\n')
    br(root, "comments", "add", ids["task"], "--actor", "w", "--message", f"see campaigns/{cid}/log.md")
    assert f'href="/campaigns/{cid}"' in c.get("/campaigns").text
    assert f'href="/campaigns/{cid}"' in c.get(f"/beads/{ids['task']}").text
    page = c.get(f"/campaigns/{cid}")
    assert page.status_code == 200 and "ran in the foreground" in page.text
    assert f'href="/i/{ids["epic"]}"' in page.text


def test_a5_deleted_issue_ids_are_linked_and_have_a_page(fresh_proj):
    root, ids, c = fresh_proj
    gone = json.loads(br(root, "create", "Gone", "--json"))["id"]
    br(root, "delete", gone, "--force")
    br(root, "comments", "add", ids["task"], "--actor", "w", "--message", f"replaces {gone}")
    assert f'href="/i/{gone}"' in c.get(f"/beads/{ids['task']}").text
    assert c.get(f"/beads/{gone}").status_code == 200
    assert f'href="/i/{gone}"' not in c.get("/issues").text


def test_a5_identity_without_identity_md_is_linked(fresh_proj):
    root, ids, c = fresh_proj
    (root / ".claude/agents/quiet-heron").mkdir()
    br(root, "comments", "add", ids["task"], "--actor", "w", "--message", "ask quiet-heron")
    assert 'href="/agents/quiet-heron"' in c.get(f"/beads/{ids['task']}").text
    assert c.get("/agents/quiet-heron").status_code == 200


def test_a9_run_record_and_deleted_issue_links_all_answer(fresh_proj):
    root, ids, c = fresh_proj
    (root / "campaigns" / f"epic-{ids['epic']}").mkdir()     # an empty run record must still have a page
    gone = json.loads(br(root, "create", "Gone", "--json"))["id"]
    br(root, "delete", gone, "--force")
    br(root, "comments", "add", ids["task"], "--actor", "w", "--message", f"replaces {gone}")
    seen, queue = set(), ["/todo", "/campaigns", "/epics", "/issues"]
    while queue:
        url = queue.pop()
        r = c.get(url)
        assert r.status_code == 200, url
        new = set(re.findall(r'(?:href|src)="?(/[^" >]*)', r.text)) - seen
        seen |= new
        queue += new
    assert {f"/i/{gone}", f"/campaigns/epic-{ids['epic']}"} <= seen


def test_names_beyond_ascii_are_linked():
    known = {"sérieux-loup", "my_proj-ab1", "pl-x"}
    for text in ("sérieux-loup", "my_proj-ab1", "担当pl-x です", "担当pl-xです", "old_pl-x"):
        spans = [s for t in text.split() for s in [t[a:b] for a, b in find_ids(t, known)]]
        assert len(spans) == 1 and spans[0] in known, text


def test_damaged_campaign_is_listed_and_search_ignores_case(tmp_path):
    seed(tmp_path)
    d = tmp_path / "campaigns" / "c-20200101-1"
    d.mkdir(parents=True)
    (d / "state.json").write_text("{}")
    c = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:7340")
    assert '<a href="/campaigns/c-20200101-1">' in c.get("/campaigns").text
    assert c.get("/campaigns/c-20200101-1").status_code == 200
    subprocess.run(["br", "create", "Straße check"], cwd=tmp_path, check=True, capture_output=True)
    assert "Straße check" in c.get("/search", params={"q": "STRASSE"}).text


def test_a5_a6_a9_issue_links_use_i_and_top_bar_is_quoted(proj):
    root, ids, c = proj
    top = c.get("/").text
    # A9: the browser check reads the top bar from quoted href attributes
    for name, url in (("Todo", "/todo"), ("Campaigns", "/campaigns"), ("Epics", "/epics")):
        assert re.search(rf'<a href="{url}">{name}', top)
    # A6: every epic is reachable at its /i/ page
    assert f'href="/i/{ids["epic"]}"' in c.get("/epics").text
    # A5: ids link to /i/<id>, on the issue's own page and on a dispatch page
    for url in (f"/i/{ids['task']}", f"/dispatches/{ids['dispatch']}", "/agents/brave-otter"):
        text = c.get(url).text
        assert f'href="/i/{ids["task"]}"' in text and 'href="/beads/' not in text


# pl-heliograph-2fwg.14.1: the round 9 findings

def meta_file(root):
    return next((root / ".claude" / "dispatch-logs").glob("*.meta.json"))


def test_r9_date_like_keys_do_not_crash_snapshot(fresh_proj):
    root = fresh_proj[0]
    with open(root / "campaigns" / "c-demo-1" / "campaign.yaml", "a") as f:
        f.write("history: {2026-01-01: extended}\n")
    out = subprocess.run([sys.executable, "-m", "dashboard", "--project", str(root), "snapshot", "--json"],
                         env={**os.environ, "PYTHONPATH": str(LIB)}, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["campaigns"]["c-demo-1"]["campaign"]["history"] == {"2026-01-01": "extended"}
    assert TestClient(create_app(root), base_url="http://127.0.0.1:7340").get("/api/snapshot").status_code == 200


def test_r9_surrogate_in_a_meta_file_does_not_break_pages(fresh_proj):
    root = fresh_proj[0]
    meta_file(root).write_text('{"dispatch_id":"2026-01-01T000000Z-abcd","worker":"\\ud800","\\udc00":1}')
    c = TestClient(create_app(root), base_url="http://127.0.0.1:7340")
    for url in ("/todo", "/campaigns", "/epics", "/issues", "/dispatches/2026-01-01T000000Z-abcd", "/api/snapshot"):
        assert c.get(url).status_code == 200, url


def test_r9_id_right_after_a_line_break_is_linked(fresh_proj):
    root, ids, _ = fresh_proj
    task = ids["task"]
    # a real newline once decoded, and a literal backslash-n that stays in the text
    for text in (f'{{"why": "blocked\\n{task} needs it"}}', f"blocked\\n{task} needs it", f"blocked\\r\\n{task}"):
        (root / "campaigns" / "c-demo-1" / "decisions.jsonl").write_text(text + "\n")
        page = TestClient(create_app(root), base_url="http://127.0.0.1:7340").get("/campaigns/c-demo-1").text
        assert f'href="/i/{task}"' in page.split("<h2>Decisions</h2>")[1], text


def test_r9_campaign_holding_a_longer_id_is_not_listed(fresh_proj):
    root, ids, _ = fresh_proj
    short = ids["task"]                                   # <epic>.1
    long = f"{short}0"                                    # <epic>.10, which br does not know
    (root / "campaigns" / "c-other").mkdir()
    (root / "campaigns" / "c-other" / "campaign.yaml").write_text(f"id: c-other\nitems:\n- id: {long}\n  epic: {long}\n")
    c = TestClient(create_app(root), base_url="http://127.0.0.1:7340")
    assert "/campaigns/c-other" not in c.get(f"/i/{short}").text
    (root / "campaigns" / "c-other" / "campaign.yaml").write_text(f"id: c-other\nitems:\n- id: {short}\n  epic: {short}\n")
    assert "/campaigns/c-other" in c.get(f"/i/{short}").text


def test_r9_background_snapshot_serves_todo_and_stays_fresh(fresh_proj, monkeypatch):
    root, ids, _ = fresh_proj
    monkeypatch.setattr("dashboard.app.REFRESH_S", 0.2)
    monkeypatch.setattr("dashboard.app.PAUSE_S", 0.1)
    with TestClient(create_app(root), base_url="http://127.0.0.1:7340") as c:
        def badge():
            return int(re.search(r"Todo <b>(\d+)</b>", c.get("/campaigns").text)[1])
        before = badge()
        assert "as of " not in c.get("/issues").text
        gate = br(root, "create", "Second gate", "--type", "gate", "--assignee", "owner", "--parent", ids["epic"],
                  "--labels", "initiative:demo,gate:plan", "--json")
        gid = json.loads(gate)["id"]
        deadline = time.monotonic() + 10
        while badge() == before and time.monotonic() < deadline:
            time.sleep(0.2)
        assert badge() == before + 1
        assert f'href="/i/{gid}"' in c.get("/").text


def test_r9_todo_is_not_rebuilt_per_request(fresh_proj, monkeypatch):
    root = fresh_proj[0]
    calls = []
    real = Project.todo
    monkeypatch.setattr(Project, "todo", lambda self: calls.append(1) or real(self))
    monkeypatch.setattr("dashboard.app.REFRESH_S", 600)
    with TestClient(create_app(root), base_url="http://127.0.0.1:7340") as c:
        for url in ("/", "/todo", "/todo", "/campaigns"):
            assert c.get(url).status_code == 200
    assert len(calls) == 1


def test_r9_removed_beads_copy_is_made_again(fresh_proj, tmp_path, monkeypatch):
    root, ids, _ = fresh_proj
    (tmp_path / "t").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "t"))
    c = TestClient(create_app(root), base_url="http://127.0.0.1:7340")
    url = f"/i/{ids['task']}"
    assert c.get(url).status_code == 200
    copy = next((tmp_path / "t").glob("heliograph-dashboard-*"))
    shutil.rmtree(copy)                                   # the whole copy
    assert c.get(url).status_code == 200
    copy = next((tmp_path / "t").glob("heliograph-dashboard-*"))
    (copy / ".beads" / "issues.jsonl").unlink()           # one file of it
    assert c.get(url).status_code == 200
    assert (copy / ".beads" / "issues.jsonl").exists()


def test_r9_only_waits_that_need_the_owner_are_listed(fresh_proj):
    root = fresh_proj[0]
    mark = meta_file(root).with_name("2026-01-01T000000Z-abcd-brave-otter-x.result.waiting")

    def waiting(text):
        mark.write_text(text)
        return [t for t in Project(root).todo() if t["kind"] == "waiting"]

    def at(seconds):
        return f"waiting for budget until {datetime.fromtimestamp(time.time() + seconds):%F %T}\n"

    assert waiting(at(1800)) == []                        # resumes by itself
    assert waiting(at(-3600))                             # the worker did not come back
    assert waiting("OWNER ACTION: worker ran out of budget 3 times; waiting until x is deleted\n")
    assert waiting("waiting for budget until soon\n")


def test_r9_expired_busy_is_not_shown(fresh_proj, tmp_path, monkeypatch):
    root = fresh_proj[0]
    monkeypatch.setenv("HELIOGRAPH_USAGE_DIR", str(tmp_path))
    (tmp_path / "ledger.json").write_text(json.dumps({"busy_until": time.time() - 5}))
    assert "busy" not in Project(root).usage()
    until = time.time() + 3600
    (tmp_path / "ledger.json").write_text(json.dumps({"busy_until": until}))
    assert f"busy until {datetime.fromtimestamp(until):%a %d %b %H:%M}" in Project(root).usage()


def test_r9_urls_are_clickable(fresh_proj):
    root, ids, _ = fresh_proj
    pr = "https://github.com/o/r/pull/59"
    br(root, "comments", "add", ids["task"], "--actor", "a", "--message",
       f'PR {pr}. (see http://x.test/a_(b)) <b> https://x.test/?q=1&r="z {ids["epic"]}')
    page = TestClient(create_app(root), base_url="http://127.0.0.1:7340").get(f"/i/{ids['task']}").text
    for url in (pr, "http://x.test/a_(b)", "https://x.test/?q=1&amp;r="):
        assert f'<a href="{url}" rel="noreferrer">{url}</a>' in page, url
    assert "&lt;b&gt;" in page and f'href="/i/{ids["epic"]}"' in page
    assert 'href="javascript' not in page


# pl-heliograph-2fwg.15.1: the round 10 findings

def test_r02_ids_after_a_newline_in_campaign_and_state_values_are_linked(fresh_proj):
    root, ids, _ = fresh_proj
    camp, task = root / "campaigns" / "c-demo-1", ids["task"]
    with open(camp / "campaign.yaml", "a") as f:
        f.write(f'notes: {{why: "blocked\\n{task}"}}\n')
    (camp / "state.json").write_text(json.dumps({"log": [f"blocked\n{task}"]}))
    page = TestClient(create_app(root), base_url="http://127.0.0.1:7340").get("/campaigns/c-demo-1").text
    fields_ = page.split("<h2>Campaign</h2>")[1].split("<h2>Decisions</h2>")[0]
    for part in fields_.split("<h2>State</h2>"):
        assert f'href="/i/{task}"' in part


@pytest.mark.parametrize("name", [
    "\u0905\u0928\u093f\u0932",                  # Hindi, with a vowel sign
    unicodedata.normalize("NFD", "Ren\u00e9e"),  # decomposed accent
    "\u0646\u0631\u200c\u06af\u0633",            # Persian, with a zero-width non-joiner
])
def test_r10_identity_name_with_combining_marks_is_linked(fresh_proj, name):
    root, ids, _ = fresh_proj
    (root / ".claude" / "agents" / name).mkdir(parents=True)
    (root / ".claude" / "agents" / name / "identity.md").write_text("identity\n")
    meta_file(root).write_text(json.dumps({"dispatch_id": ids["dispatch"], "worker": name}))
    c = TestClient(create_app(root), base_url="http://127.0.0.1:7340")
    url = f"/agents/{quote(name)}"
    assert c.get(url).status_code == 200
    assert f'href="{url}">{name}</a>' in c.get(f"/dispatches/{ids['dispatch']}").text


def test_r10_name_is_not_matched_inside_a_longer_accented_word():
    nfd = unicodedata.normalize("NFD", "Ren\u00e9e")
    assert find_ids(nfd, {"Rene"}) == []
    assert find_ids(nfd, {"Rene", nfd}) == [(0, len(nfd))]


# pl-heliograph-2fwg.16.1: the round 11 findings

def test_r02_id_after_a_newline_in_a_decision_entry_is_linked(fresh_proj):
    root, ids, _ = fresh_proj
    task = ids["task"]
    (root / "campaigns" / "c-demo-1" / "decisions.jsonl").write_text(
        json.dumps({"why": f"blocked\n{task} needs it", "also": [f"x\n{task}"]}) + "\n")
    page = TestClient(create_app(root), base_url="http://127.0.0.1:7340").get("/campaigns/c-demo-1").text
    assert page.split("<h2>Decisions</h2>")[1].count(f'href="/i/{task}">{task}</a>') == 2


@pytest.mark.parametrize("mark", ["\u200c\u0647\u0627", "\u200d", "\ufe0f", "\u034f", "\U000e0100"],
                         ids=["zwnj-suffix", "zwj", "variation-selector", "grapheme-joiner", "selector-supplement"])
def test_r11_id_next_to_an_invisible_character_is_linked(fresh_proj, mark):
    root, ids, _ = fresh_proj
    task = ids["task"]
    br(root, "comments", "add", task, "--actor", "a", "--message", f"see {task}{mark} end, and x{mark}{task} too")
    page = TestClient(create_app(root), base_url="http://127.0.0.1:7340").get(f"/i/{task}").text
    said = page.split("<h2>Comments</h2>")[1].split("<h2>")[0]
    assert said.count(f'href="/i/{task}">{task}</a>') == 2


def test_r11_longest_known_name_wins_over_an_invisible_boundary():
    name = "\u0646\u0631\u200c\u06af\u0633"
    assert find_ids(name, {name, name.split("\u200c")[0]}) == [(0, len(name))]
    assert find_ids(name + "\u200c\u0647\u0627", {name}) == [(0, len(name))]
