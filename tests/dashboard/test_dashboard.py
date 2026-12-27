import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
HERE = Path(__file__).resolve().parent
LIB = HERE.parents[1] / "heliograph" / "lib"
sys.path[:0] = [str(LIB), str(HERE)]

from fastapi.testclient import TestClient  # noqa: E402

from dashboard.app import create_app, find_ids  # noqa: E402
from seed_project import seed  # noqa: E402


@pytest.fixture(scope="module")
def proj(tmp_path_factory):
    root = tmp_path_factory.mktemp("p")
    return root, seed(root), TestClient(create_app(root))


def files(root):
    return {str(f): f.read_bytes() for f in root.rglob("*") if f.is_file() and ".git" not in f.parts and ".db" not in f.name}


def test_pages_links_readonly(proj):
    root, ids, c = proj
    before = files(root)
    for url in ("/todo", "/campaigns", "/epics", "/search?q=demo", f"/beads/{ids['task']}", f"/beads/{ids['task']}.json",
                "/campaigns/c-demo-1", "/agents/brave-otter", f"/dispatches/{ids['dispatch']}"):
        assert c.get(url).status_code == 200, url
    assert "Demo &lt;epic&gt;" in c.get("/epics").text
    assert f'href="/beads/{ids["epic"]}"' in c.get("/campaigns/c-demo-1").text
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
