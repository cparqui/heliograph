"""Golden-text tests for `campaign todo` (fake br + fake gh)."""
import json

from campaign import config, guide, report, store
from campaign.cli import main as campaign_main
from campaign.handlers import build
from fake_beads import FakeBeads
from fakes import World

PR = "https://github.com/acme/heliograph/pull/6"


def fake_gh(state="OPEN", mergeable="MERGEABLE", fail=False):
    calls = []

    def gh(args):
        calls.append(args)
        if fail:
            return None
        if "state,mergeable,url" in args:
            return json.dumps({"state": state, "mergeable": mergeable, "url": PR})
        if args[:2] == ["pr", "view"] and "url" in args:
            return json.dumps({"url": PR})
        return None
    gh.calls = calls
    return gh


def build_gate(**kw):
    return {"id": "pl-g.1", "title": "Gate: build-to-deploy", "issue_type": "gate", "status": "open",
            "assignee": "tai", "labels": ["gate:build-to-deploy", "repo:heliograph"], "comments": [], "dependent_count": 2,
            "description": f"## What's being approved\n\nMerge PR {PR} for E1 (tests: 12 passed).\n", **kw}


def test_build_gate_open_pr_golden(tmp_path):
    it = guide.gate_item(build_gate(), tmp_path, "tai", fake_gh())
    assert it.steps == [
        "Read what it delivers: Merge PR https://github.com/acme/heliograph/pull/6 for E1 (tests: 12 passed).",
        "Review the change: `gh pr view 6 -R acme/heliograph --web` (browser) or `gh pr diff 6 -R acme/heliograph` (terminal). "
        "Check the tests status in the description above.",
        "Merge it yourself on GitHub (the agent never merges; merging approves this gate): `gh pr merge 6 -R acme/heliograph --merge` or press Merge on the PR page.",
        "Update your checkout: `git -C heliograph pull --ff-only`",
        'Approve: `br close pl-g.1 --reason "approved: <note>" --actor tai`',
        'To request changes instead: `br comments add pl-g.1 --message "revise: <what to change>" --actor tai`. '
        "The integrator picks the comment up on the next campaign run, fixes it on the same PR, and re-opens this gate.",
    ]


def test_build_gate_conflicting_does_not_say_merge(tmp_path):
    it = guide.gate_item(build_gate(), tmp_path, "tai", fake_gh(mergeable="CONFLICTING"))
    text = "\n".join(it.steps)
    assert "CONFLICTS" in text and "do not merge it" in text and "/dispatch" in text
    assert "gh pr merge" not in text


def test_build_gate_merged_and_gh_missing(tmp_path):
    assert "already merged" in "\n".join(guide.gate_item(build_gate(), tmp_path, "tai", fake_gh("MERGED")).steps)
    assert "gh is unavailable" in "\n".join(guide.gate_item(build_gate(), tmp_path, "tai", fake_gh(fail=True)).steps)


def test_build_gate_without_pr_tells_how_to_link(tmp_path):
    g = build_gate(description="no link here")
    text = "\n".join(guide.gate_item(g, tmp_path, "tai", fake_gh()).steps)
    assert 'br comments add pl-g.1 --message "PR <url>"' in text


def test_charter_gate_golden(tmp_path):
    g = {"id": "pl-c.1", "title": "Charter: approve charter/e1", "labels": ["gate:charter"], "description": ""}
    it = guide.gate_item(g, tmp_path, "tai", fake_gh())
    assert it.steps[0] == "Read the charter diff in the lab repo: `git -C <lab-repo> diff main...charter/e1` " \
                          "(or `git -C <lab-repo> log -p main..charter/e1`)"
    assert it.steps[1].startswith('Approve: `br close pl-c.1 --reason "approved: <note>" --actor tai`')
    assert 'revise: <what to change>' in it.steps[2]


def mk_campaign(root, cid="c-1", status="draft", items=("e1",)):
    cdir = root / cid
    store.save_campaign(cdir, {"id": cid, "items": [{"epic": e, "kind": "build"} for e in items]})
    store.save_state(cdir, {"status": status, "items": {}})
    return cdir


def test_draft_parked_and_control_cases(tmp_path):
    root = tmp_path / "campaigns"
    mk_campaign(root, "c-1", "draft")
    cdir = mk_campaign(root, "c-2", "paused", ("e2", "e3", "e4"))
    st = store.load_state(cdir)
    st["items"] = {"e2": {"status": "paused", "reason": "usage ceiling: 5h at 70%"},
                   "e3": {"status": "parked", "reason": "integrator finished but no PR url and no gate recorded"},
                   "e4": {"status": "parked", "reason": "review loop exhausted after 2 revisions"}}
    store.save_state(cdir, st)
    (cdir / "PAUSE").write_text("x")
    items = guide.collect(root, tmp_path, FakeBeads(), fake_gh(), "tai")
    text = guide.render(items)
    assert "`campaign show c-1`" in text and "`campaign approve c-1 --by tai`" in text and "`campaign run c-1`" in text
    assert "usage ceiling" not in text                    # a usage pause resumes by itself: not a stopped epic
    assert 'br comments add e3 --message "PR https://github.com/<owner>/<repo>/pull/<N>" --actor tai' in text
    assert "`br comments list e4`" in text and "retry_parked: true" in text
    assert "PAUSE file present" in text and "rm campaigns/c-2/PAUSE" in text
    assert items[0].kind == "draft"                       # unblocks 1 item... ordering is by unblocks desc
    top = guide.top(items, 3)
    assert top.count("\n") >= 3 and "more, 1 hold: `campaign todo`" in top


def test_gates_ordered_by_unblocks_and_listed(tmp_path):
    root = tmp_path / "campaigns"
    b = FakeBeads()
    b.issues["g-a"] = {**build_gate(), "id": "g-a", "dependent_count": 1, "comments": []}
    b.issues["g-b"] = {**build_gate(), "id": "g-b", "dependent_count": 5, "comments": []}
    items = guide.collect(root, tmp_path, b, fake_gh(), "tai")
    assert [i.ref for i in items] == ["g-b", "g-a"]


def test_cli_todo_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HELIOGRAPH_META_REPO", str(tmp_path))
    monkeypatch.setattr("campaign.cli.default_br", lambda meta: FakeBeads())
    mk_campaign(tmp_path / "campaigns")
    assert campaign_main(["todo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["kind"] == "draft" and data[0]["steps"][1].startswith("Approve: `campaign approve c-1 --by")
    assert campaign_main(["todo"]) == 0
    assert "[draft]" in capsys.readouterr().out


def test_digest_includes_top_todo(tmp_path):
    root = tmp_path / "campaigns"
    mk_campaign(root)
    cfg = config.load(tmp_path)
    top = report.todo_top(root, tmp_path, cfg, FakeBeads(), fake_gh())
    text = report.build_digest(root, 0, 10, None, todo=top)
    assert text.index("Waiting on you") < text.index("## Finished") and "c-1" in text


def test_bare_pr_number_is_resolved(tmp_path):
    w = World(tmp_path)
    w.task("E1.1")
    w.task("E1.9", assignee="ivy")
    w.plans["E1.1"], w.plans["E1.9"] = [w.ready()], [w.ready()]
    w.issues["E1.9"]["comments"].append({"author": "ivy", "text": "integrated; PR #6 opened"})
    gh = fake_gh()
    r = build.run("E1", w.ctx(budget={"pm_identity": "pm1", "gh": gh}))
    assert r.status == "done" and f"pr:{PR}" in r.artifacts
    assert any(PR in " ".join(c[1]) for c in w.calls if c[0] == "br" and c[1][0] == "create")
    assert ["pr", "view", "6", "--json", "url"] in gh.calls


def test_bare_pr_unresolvable_still_parks(tmp_path):
    w = World(tmp_path)
    w.task("E1.1")
    w.task("E1.9", assignee="ivy")
    w.plans["E1.1"], w.plans["E1.9"] = [w.ready()], [w.ready()]
    w.issues["E1.9"]["comments"].append({"author": "ivy", "text": "PR #6"})
    r = build.run("E1", w.ctx(budget={"gh": fake_gh(fail=True)}))
    assert r.status == "parked" and "no PR url" in r.reason
