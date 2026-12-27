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

from dashboard.app import create_app  # noqa: E402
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
