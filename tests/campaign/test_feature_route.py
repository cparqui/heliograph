"""A kind:feature, needs:charter epic goes through pull and the driver to the feature handler (pl-j617)."""
import shutil
import subprocess

import pytest

from campaign import config, driver, pull, store
from campaign.handlers import REGISTRY, build, feature_loop
from campaign.types import Result
from test_feature_handler import SANDBOX, TEMPLATE, commit_sandbox


@pytest.mark.skipif(not shutil.which("br"), reason="br not installed")
@pytest.mark.parametrize("old_draft", [None, "undone", "parked"])
def test_feature_charter_awaits_its_gate_then_runs_rounds(tmp_path, monkeypatch, old_draft):
    meta, repo = tmp_path / "meta", tmp_path / "meta" / "service-a"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    commit_sandbox(repo, SANDBOX)
    subprocess.run(["br", "init", "--prefix", "t"], cwd=meta, check=True, capture_output=True)
    br = build.default_br(meta)
    epic = build._one(br("create", "Feature", "--type", "epic", "--labels",
                         "kind:feature,needs:charter,initiative:x,phase:build"))["id"]
    task = build._one(br("create", "Charter", "--parent", epic, "--labels", "role:researcher"))["id"]
    br("update", task, "--status", "ready_for_merge", json=False)
    shutil.copytree(TEMPLATE, meta / "features" / epic)
    rounds = []
    monkeypatch.setattr(feature_loop.Loop, "run", lambda self: rounds.append(1) or Result("done", "passed"))

    cfg = config.load(meta, {"initiative": "x"})
    cfg["reposync"] = False
    root = tmp_path / "campaigns"
    camp = pull.pull(root, cfg, br, 0.0)
    assert [n["id"] for n in camp["items"]] == [epic]
    cdir, nid = root / camp["id"], f"{epic}#charter"
    if old_draft:  # as drafted before the fix
        camp["items"][0]["after"] = [f"{nid}-gate"]
        base = {"epic": epic, "stage": "charter", "title": "c", "work": 0.0}
        camp["items"][:0] = [{"id": nid, "kind": "charter", "after": [], **base},
                             {"id": f"{nid}-gate", "kind": "gate", "of": nid, "after": [nid], **base}]
    camp["approved"] = {"hash": store.items_hash(camp["items"])}
    store.save_campaign(cdir, camp)
    state = {"status": "approved", "items": {}}
    if old_draft == "parked":
        state["items"][nid] = {"status": "parked", "reason": "budget['series'] missing: name the series"}
    store.save_state(cdir, state)

    clock, asked = [0.0], []

    def sleep(s):
        clock[0] += s
        for g in br("list", "--type", "gate")["issues"] if not asked else []:
            asked.append(g["id"])
            br("close", g["id"], "--reason", "approved: go", json=False)

    driver.run_campaign(cdir, meta, cfg, br, REGISTRY, now=lambda: clock[0], sleep=sleep,
                        probe=lambda: {})
    items = store.load_state(cdir)["items"]
    assert len(asked) == 1 and rounds == [1]
    assert items[epic]["status"] == "done", items
