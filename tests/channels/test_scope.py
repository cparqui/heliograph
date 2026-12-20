"""Initiative scope: gates outside `initiatives` are never sent, listed, counted or actionable."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

from channels import cli  # noqa: E402
from channels.base import FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge, gate_hash  # noqa: E402
from channels.telegram import ConfigError  # noqa: E402
from test_channels import FakeBr  # noqa: E402


def mk(tmp_path, initiatives, state=None):
    br = FakeBr()
    br.gate("in1")
    br.issues["in1"]["labels"] = ["gate:x", "initiative:campaign-driver"]
    br.gate("out1")
    br.issues["out1"]["labels"] = ["gate:x", "initiative:other"]
    br.gate("bare1")
    out = tmp_path / "out.jsonl"
    sp = tmp_path / "state.json"
    if state:
        sp.write_text(json.dumps(state))
    ch = FileChannel(out)
    return Bridge(ch, br, "tai", sp, tmp_path / "campaigns", initiatives=initiatives, meta=tmp_path,
                  gh=lambda a: None), br, out


def sent_text(out):
    return out.read_text() if out.exists() else ""


def test_in_set_sent_others_not(tmp_path):
    b, br, out = mk(tmp_path, ["campaign-driver", "amoeba-roadmap"])
    assert b.push_gates() == 1
    t = sent_text(out)
    assert "in1" in t and "out1" not in t and "bare1" not in t
    assert set(b.state["gates"]) == {"in1"}


def test_gates_command_and_todo_ignore_other(tmp_path):
    b, br, out = mk(tmp_path, ["campaign-driver"])
    b.handle(Reply("text", "/gates", "1"))
    b.handle(Reply("text", "/todo", "2"))
    t = sent_text(out)
    assert "out1" not in t and "bare1" not in t and "in1" in t
    assert b.todo() == 1


def test_button_on_out_of_scope_gate_refused(tmp_path):
    b, br, out = mk(tmp_path, ["campaign-driver"])
    h = gate_hash(br.issues["out1"])
    b.handle(Reply("action", f"g:out1:a:{h}", "9"))
    assert br.issues["out1"]["status"] == "open"
    assert "not a campaign gate" in sent_text(out)


def test_star_sends_all(tmp_path):
    b, br, out = mk(tmp_path, ["*"])
    assert b.push_gates() == 3


def test_state_pruned_on_start(tmp_path):
    st = {"gates": {"in1": "aaaaaaaa", "out1": "bbbbbbbb"}, "refs": {"r1": "in1", "r2": "out1"},
          "prompts": {"p1": {"gate": "out1", "hash": "x"}}}
    b, br, out = mk(tmp_path, ["campaign-driver"], st)
    assert set(b.state["gates"]) == {"in1"}
    assert b.state["refs"] == {"r1": "in1"} and b.state["prompts"] == {}
    assert json.loads((tmp_path / "state.json").read_text())["refs"] == {"r1": "in1"}


def test_empty_initiatives_rejected(tmp_path):
    with pytest.raises(ValueError):
        mk(tmp_path, [])


def test_missing_key_derives_from_campaign_configs(tmp_path):
    hd = tmp_path / ".heliograph"
    hd.mkdir()
    (hd / "campaign.yaml").write_text("initiative: campaign-driver\n")
    (hd / "campaign-amoeba.yaml").write_text("initiative: amoeba-roadmap\n")
    assert cli.resolve_initiatives({}, tmp_path) == ["amoeba-roadmap", "campaign-driver"]
    assert cli.resolve_initiatives({"initiatives": ["x"]}, tmp_path) == ["x"]


def test_missing_key_no_configs_refuses(tmp_path):
    (tmp_path / ".heliograph").mkdir()
    with pytest.raises(ConfigError, match="initiatives"):
        cli.resolve_initiatives({}, tmp_path)


def test_cli_refuses_to_start(tmp_path, capsys):
    hd = tmp_path / ".heliograph"
    hd.mkdir()
    (hd / "channels.yaml").write_text("channel: file\nowner: tai\n")
    rc = cli.main(["--project", str(tmp_path), "gates"], channel=FileChannel(tmp_path / "o.jsonl"))
    assert rc == 2 and "initiatives" in capsys.readouterr().err
