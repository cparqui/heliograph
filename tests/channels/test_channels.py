import json
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

from channels import cli  # noqa: E402
from channels.base import Action, FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge, BrError, gate_hash  # noqa: E402
from channels.telegram import ConfigError, Telegram, TelegramError, load_token, urllib_transport  # noqa: E402


class FakeBr:
    def __init__(self):
        self.issues = {}
        self.calls = []

    def gate(self, id, title="Approve X", desc="d", assignee="tai", updated="t1"):
        self.issues[id] = {"id": id, "title": title, "description": desc, "assignee": assignee,
                           "updated_at": updated, "issue_type": "gate", "status": "open"}

    def __call__(self, *args, json=True):
        self.calls.append(args)
        if args[0] == "list":
            who = args[args.index("--assignee") + 1] if "--assignee" in args else None
            label = args[args.index("--label") + 1] if "--label" in args else None
            return [dict(i) for i in self.issues.values()
                    if i["issue_type"] == "gate" and i["status"] == "open" and who in (None, i["assignee"])
                    and (label is None or label in i.get("labels", []))]
        if args[0] == "show":
            if args[1] not in self.issues:
                raise BrError("not found")
            return [dict(self.issues[args[1]])]
        if args[0] == "close":
            self.issues[args[1]]["status"] = "closed"
            self.issues[args[1]]["reason"] = args[args.index("--reason") + 1]
            return ""
        if args[0] == "comments":
            self.issues.setdefault("_c", []) if False else None
            self.issues[args[2]].setdefault("comments", []).append(args[args.index("--message") + 1])
            return ""
        raise AssertionError(args)


class FakeTransport:
    def __init__(self):
        self.updates, self.sent, self.calls = [], [], []
        self.n = 100

    def __call__(self, method, payload, timeout):
        self.calls.append((method, payload))
        if method == "getUpdates":
            ups = [u for u in self.updates if u["update_id"] >= payload["offset"]]
            return ups
        if method == "sendMessage":
            self.n += 1
            self.sent.append(payload)
            return {"message_id": self.n}
        return True


def tg(tmp_path, tr=None, chats=("42",)):
    tr = tr or FakeTransport()
    return Telegram(tr, list(chats), tmp_path / "off"), tr


# ---- telegram -------------------------------------------------------------
def test_allowlist_ignores_and_counts(tmp_path):
    t, tr = tg(tmp_path)
    tr.updates = [
        {"update_id": 1, "message": {"message_id": 1, "chat": {"id": 999}, "text": "hi"}},
        {"update_id": 2, "callback_query": {"id": "cb", "data": "g:x:a:00000000",
                                            "message": {"message_id": 5, "chat": {"id": 999}}}},
        {"update_id": 3, "message": {"message_id": 2, "chat": {"id": 42}, "text": "ok",
                                     "reply_to_message": {"message_id": 7}}},
    ]
    rs = t.poll()
    assert [(r.kind, r.payload, r.ref) for r in rs] == [("text", "ok", "42:7")]
    assert t.ignored == 2
    assert (tmp_path / "off").read_text() == "4"
    t.poll()  # offset persisted: nothing replays
    assert tr.calls[-1][1]["offset"] == 4
    assert Telegram(tr, ["42"], tmp_path / "off")._offset() == 4


def test_callback_reply_and_ack(tmp_path):
    t, tr = tg(tmp_path)
    tr.updates = [{"update_id": 1, "callback_query": {"id": "cb1", "data": "g:a:a:12345678",
                                                      "message": {"message_id": 5, "chat": {"id": 42}}}}]
    (r,) = t.poll()
    assert (r.kind, r.payload, r.ref) == ("action", "g:a:a:12345678", "42:5")
    t.ack(r, "done")
    assert tr.calls[-1] == ("answerCallbackQuery", {"callback_query_id": "cb1", "text": "done"})


def test_send_keyboard_cap_and_empty_allowlist(tmp_path):
    t, tr = tg(tmp_path)
    ref = t.send("x" * 9000, [Action("g:1:a:00000000", "Approve")])
    assert ref == "42:101"
    body = tr.sent[0]
    assert len(body["text"]) <= 3500
    assert body["reply_markup"]["inline_keyboard"][0][0] == {"text": "Approve", "callback_data": "g:1:a:00000000"}
    t.send("q", force_reply=True, ref="42:101")
    assert tr.sent[1]["reply_markup"]["force_reply"] and tr.sent[1]["reply_to_message_id"] == 101
    with pytest.raises(ConfigError):
        Telegram(tr, [], tmp_path / "o")


def test_token_loading_and_permissions(tmp_path, caplog):
    assert load_token({}, {"HELIOGRAPH_TELEGRAM_TOKEN": " abc "}) == "abc"
    f = tmp_path / "tok"
    f.write_text("filetok\n")
    f.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        assert load_token({"token_file": str(f)}, {}) == "filetok"
    assert "accessible" in caplog.text and "filetok" not in caplog.text
    f.chmod(0o600)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        load_token({"token_file": str(f)}, {})
    assert not caplog.records
    with pytest.raises(ConfigError):
        load_token({}, {})


def test_transport_errors_do_not_leak_token(monkeypatch):
    import urllib.request
    def boom(req, timeout):
        raise OSError(f"connect failed {req.full_url}")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(TelegramError) as e:
        urllib_transport("SECRET:TOKEN")("getMe", {}, 1)
    assert "SECRET" not in str(e.value) and "SECRET" not in repr(e.value.__cause__)


# ---- bridge ---------------------------------------------------------------
def bridge(tmp_path, br=None, ch=None, run=None):
    br = br or FakeBr()
    ch = ch or FileChannel(tmp_path / "out.jsonl")
    (tmp_path / "campaigns" / "c1").mkdir(parents=True, exist_ok=True)
    return Bridge(ch, br, "tai", tmp_path / "state.json", tmp_path / "campaigns", run, initiatives=["*"]), br, ch


def outbox(tmp_path):
    p = tmp_path / "out.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_gate_sent_once_and_resent_on_change(tmp_path):
    b, br, _ = bridge(tmp_path)
    br.gate("pl-g.1")
    br.gate("pl-other", assignee="someone")
    assert b.push_gates() == 1 and b.push_gates() == 0
    msgs = outbox(tmp_path)
    assert len(msgs) == 1 and [a["label"] for a in msgs[0]["actions"]] == ["Approve", "Revise", "View"]
    assert all(len(a["id"].encode()) <= 64 for a in msgs[0]["actions"])
    b2 = Bridge(FileChannel(tmp_path / "out.jsonl"), br, "tai", tmp_path / "state.json", initiatives=["*"])
    assert b2.push_gates() == 0            # state survives restart
    br.issues["pl-g.1"]["description"] = "changed"
    assert b2.push_gates() == 1


def test_approve_button(tmp_path):
    b, br, ch = bridge(tmp_path)
    br.gate("pl-g.1")
    b.push_gates()
    cb = outbox(tmp_path)[0]["actions"][0]["id"]
    b.handle(Reply("action", cb, "42", "f1"))
    assert br.issues["pl-g.1"]["status"] == "closed"
    assert br.issues["pl-g.1"]["reason"] == "approved: via telegram"


def test_stale_button_rejected(tmp_path):
    b, br, ch = bridge(tmp_path)
    br.gate("pl-g.1")
    b.push_gates()
    cb = outbox(tmp_path)[0]["actions"][0]["id"]
    br.issues["pl-g.1"]["title"] = "Approve Y"
    b.handle(Reply("action", cb, "42", "f1"))
    assert br.issues["pl-g.1"]["status"] == "open"
    assert "changed" in outbox(tmp_path)[-1]["text"]
    assert ch.acks


def test_revise_flow(tmp_path):
    b, br, _ = bridge(tmp_path)
    br.gate("pl-g.1")
    b.push_gates()
    cb = outbox(tmp_path)[0]["actions"][1]["id"]
    b.handle(Reply("action", cb, "42", "f1"))
    prompt = outbox(tmp_path)[-1]
    assert prompt["force_reply"] and br.issues["pl-g.1"]["status"] == "open"
    b.handle(Reply("text", "use 2 workers", "42", prompt["ref"]))
    assert br.issues["pl-g.1"]["reason"] == "revise: use 2 workers"
    assert br.issues["pl-g.1"]["status"] == "closed"


def test_revise_after_gate_changed_is_rejected(tmp_path):
    b, br, _ = bridge(tmp_path)
    br.gate("pl-g.1")
    b.push_gates()
    b.handle(Reply("action", outbox(tmp_path)[0]["actions"][1]["id"], "42", "f1"))
    prompt = outbox(tmp_path)[-1]["ref"]
    br.issues["pl-g.1"]["updated_at"] = "t2"
    b.handle(Reply("text", "late", "42", prompt))
    assert br.issues["pl-g.1"]["status"] == "open"


def test_text_reply_becomes_comment(tmp_path):
    b, br, _ = bridge(tmp_path)
    br.gate("pl-g.1")
    b.push_gates()
    b.handle(Reply("text", "what about X?", "42", "f1"))
    assert br.issues["pl-g.1"]["comments"] == ["[via telegram] what about X?"]
    b.handle(Reply("text", "stray", "42", None))     # no ref: no comment, hint only
    assert len(br.issues["pl-g.1"]["comments"]) == 1


def test_commands(tmp_path):
    runs = []
    def run(argv):
        runs.append(argv)
        return json.dumps([{"id": "c1", "status": "running", "items": {"e1": "done"}}])
    b, br, _ = bridge(tmp_path, run=run)
    br.gate("pl-g.1")
    b.handle(Reply("text", "/gates", "42"))
    assert len(outbox(tmp_path)) == 1
    b.handle(Reply("text", "/gates", "42"))            # forced resend
    assert len(outbox(tmp_path)) == 2
    b.handle(Reply("text", "/status", "42"))
    assert outbox(tmp_path)[-1]["text"] == "No campaign running."      # /status reads campaigns/ (see test_status.py)
    b.handle(Reply("text", "/pause c1", "42"))
    assert (tmp_path / "campaigns" / "c1" / "PAUSE").exists()
    b.handle(Reply("text", "/pause ../etc", "42"))
    b.handle(Reply("text", "/pause nope", "42"))
    assert not (tmp_path / "etc").exists() and "no such campaign" in outbox(tmp_path)[-1]["text"]
    b.handle(Reply("text", "/help", "42"))
    assert "/pause" in outbox(tmp_path)[-1]["text"]


def test_br_failure_is_reported_not_raised(tmp_path):
    b, br, _ = bridge(tmp_path)
    br.gate("pl-g.1")
    b.push_gates()
    cb = outbox(tmp_path)[0]["actions"][0]["id"]
    def bad(*a, json=True):
        if a[0] == "close":
            raise BrError("db locked")
        return FakeBr.__call__(br, *a, json=json)
    b.br = bad
    b.handle(Reply("action", cb, "42", "f1"))
    assert "db locked" in outbox(tmp_path)[-1]["text"]


def test_long_gate_id_falls_back_to_no_buttons(tmp_path):
    b, br, _ = bridge(tmp_path)
    br.gate("pl-" + "x" * 60)
    b.push_gates()
    assert outbox(tmp_path)[0]["actions"] == []


# ---- end to end through Telegram + CLI --------------------------------------
def test_end_to_end_telegram(tmp_path):
    t, tr = tg(tmp_path)
    b, br, _ = bridge(tmp_path, ch=t)
    br.gate("pl-g.1")
    b.push_gates()
    data = tr.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    tr.updates = [{"update_id": 9, "callback_query": {"id": "c", "data": data,
                                                      "message": {"message_id": 101, "chat": {"id": 42}}}}]
    assert b.step() == 1
    assert br.issues["pl-g.1"]["status"] == "closed"


def test_cli_send_and_gates(tmp_path, monkeypatch, capsys):
    ch = FileChannel(tmp_path / "o.jsonl")
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO("summary text"))
    assert cli.main(["--project", str(tmp_path), "send", "--file", "/d/x.md"], channel=ch) == 0
    assert "summary text" in outbox_path(tmp_path / "o.jsonl")[0]["text"]
    br = FakeBr()
    br.gate("pl-g.1")
    b = Bridge(ch, br, "tai", tmp_path / "s.json", initiatives=["*"])
    assert cli.main(["--project", str(tmp_path), "gates"], channel=ch, bridge=b) == 0
    assert "sent 1" in capsys.readouterr().out


def test_cli_send_falls_back_to_file(tmp_path, monkeypatch):
    import io
    f = tmp_path / "d.md"
    f.write_text("digest body")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    ch = FileChannel(tmp_path / "o.jsonl")
    cli.main(["--project", str(tmp_path), "send", "--file", str(f)], channel=ch)
    assert outbox_path(tmp_path / "o.jsonl")[0]["text"] == "digest body"


def test_cli_config_error_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HELIOGRAPH_TELEGRAM_TOKEN", raising=False)
    assert cli.main(["--project", str(tmp_path), "gates", "--channel", "telegram"]) == 2
    assert "token" in capsys.readouterr().err


def outbox_path(p):
    return [json.loads(l) for l in Path(p).read_text().splitlines()]


def test_gate_hash_sensitive_to_fields():
    g = {"id": "a", "title": "t", "description": "d", "updated_at": "u"}
    assert len(gate_hash(g)) == 8
    for k in ("title", "description", "updated_at"):
        assert gate_hash({**g, k: "z"}) != gate_hash(g)
