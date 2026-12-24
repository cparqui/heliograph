"""Shared fixtures: a throwaway lab repo with a series, a fake `claude` binary and fake scorer scripts."""
import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# make `experiment` importable (heliograph/lib/experiment)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

FIXTURES = Path(__file__).parent / "fixtures"

GOALS = """\
goal: test series
tuning_model: tiny
thresholds:
  precision: {min: 0.5}
holdout_margin: 0.0
max_rounds: 3
plateau: {rounds: 10, min_gain: 0.0}
max_consecutive_failures: 2
usage:
  five_hour_ceiling: 0.60
  five_hour_ceiling_at_reset: 0.90
  weekly_ceiling: 0.70
  weekly_share: 0.30
  call_guard_usd: 6
models: {analyze: opus, plan: opus, implement: sonnet}
scorer:
  tune_cmd: "python3 @TUNE@ {round_dir}"
  holdout_cmd: "python3 @HOLD@ {round_dir}"
"""

FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, re, sys
prompt = sys.argv[sys.argv.index("-p") + 1]
five = float(os.environ.get("FAKE_FIVE_HOUR", "0.1"))
if os.environ.get("FAKE_CLAUDE_FAIL") and prompt != "Reply OK":
    print(json.dumps({"type": "result", "result": "boom", "is_error": True, "total_cost_usd": 0.0}))
    sys.exit(1)
w = {"five_hour": {"utilization": five, "resetsAt": 4102444800}, "seven_day": {"utilization": 0.05, "resetsAt": 4102444800}}
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": w}}))
m = re.search(r"([^\\s`]+/rounds/\\d\\d)/spec\\.json", prompt)
if m and "planner" in prompt:
    os.makedirs(m.group(1), exist_ok=True)
    with open(os.path.join(m.group(1), "spec.json"), "w") as f:
        json.dump({"name": "t", "hypothesis": "h", "run_cmd": ["python3", os.environ["FAKE_RUN"], m.group(1)],
                   "timeout_s": 60, "parent": None, "delta": {}, "rules_only": False}, f)
g = re.search(r"([^\\s`(]+)/goals\\.yaml", prompt)
if g and "review.json" in prompt:
    with open(os.path.join(g.group(1), "review.json"), "w") as f:
        json.dump({"picks": [], "ideas": "idea-from-review", "change_request": None}, f)
print(json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.01, "num_turns": 1,
                  "usage": {"input_tokens": 1, "output_tokens": 1}}))
'''


def _exe(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _git(root, *a):
    return subprocess.run(["git", *a], cwd=root, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """bin dir with fake `claude` first on PATH; fake run/score scripts. Precision comes from $FAKE_PRECISION."""
    b = tmp_path / "bin"
    b.mkdir()
    _exe(b / "claude", FAKE_CLAUDE)
    run = _exe(b / "run.py", "import sys,pathlib\npathlib.Path(sys.argv[1],'out.txt').write_text('x')\n")
    tune = _exe(b / "tune.py", textwrap.dedent("""\
        import json,os,sys,pathlib
        pathlib.Path(sys.argv[1],'metrics.json').write_text(json.dumps({'precision': float(os.environ.get('FAKE_PRECISION','0.2'))}))
        """))
    hold = _exe(b / "hold.py", textwrap.dedent("""\
        import json,os,sys,pathlib
        pathlib.Path(sys.argv[1],'metrics_holdout.json').write_text(json.dumps({'precision': float(os.environ.get('FAKE_HOLD','0.9'))}))
        """))
    monkeypatch.setenv("PATH", f"{b}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_RUN", str(run))
    return {"tune": tune, "hold": hold, "bin": b}


@pytest.fixture
def lab(tmp_path, tools):
    """A lab git repo on branch `work` with series `s1` (goals + protected scorer data), no state yet."""
    root = tmp_path / "proj-lab"
    sd = root / "workflows" / "experiment" / "series" / "s1"
    (sd / "protected").mkdir(parents=True)
    (sd / "protected" / "gold.yaml").write_text("a: 1\n")
    (sd / "goals.yaml").write_text(GOALS.replace("@TUNE@", str(tools["tune"])).replace("@HOLD@", str(tools["hold"])))
    (root / ".gitignore").write_text("state.json\ndriver.pid\ndriver.log\nPAUSE\nSTOP\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def vote_state():
    return json.loads((FIXTURES / "amoeba_vote_state.json").read_text())
