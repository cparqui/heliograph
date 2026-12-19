"""Gate bridge: br gates <-> channel buttons. Approve/Revise close gates; free text becomes br comments."""
from __future__ import annotations

import hashlib
import json as _json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from .base import Action, Channel, Reply

log = logging.getLogger("channels.bridge")
MAX_CB = 64
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
HELP = ("/gates - list open gates assigned to you (with buttons)\n"
        "/status - campaign status\n"
        "/pause <campaign-id> - pause a campaign\n"
        "/help - this text\n"
        "Reply to a gate message with text to comment on it.")


class BrError(RuntimeError):
    pass


def default_br(project: Path) -> Callable[..., Any]:
    """Same wrapper style as campaign.handlers.build.default_br."""
    def br(*args: str, json: bool = True) -> Any:  # noqa: A002
        cmd = ["br", *map(str, args)] + (["--json"] if json else [])
        p = subprocess.run(cmd, cwd=project, capture_output=True, text=True, env={**os.environ, "RUST_LOG": "error"})
        if p.returncode != 0:
            raise BrError(f"br {args[0]} failed ({p.returncode}): {p.stderr.strip()[:300]}")
        if not json:
            return p.stdout
        return _json.loads(p.stdout) if p.stdout.strip() else None
    return br


def default_run(project: Path) -> Callable[[list[str]], str]:
    def run(argv: list[str]) -> str:
        env = {**os.environ, "HELIOGRAPH_META_REPO": str(project),
               "PYTHONPATH": str(Path(__file__).resolve().parents[1]) + os.pathsep + os.environ.get("PYTHONPATH", "")}
        p = subprocess.run([sys.executable, "-m", *argv], cwd=project, capture_output=True, text=True, env=env, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip()[-300:] or f"exit {p.returncode}")
        return p.stdout
    return run


def gate_hash(g: dict) -> str:
    s = "\n".join(str(g.get(k) or "") for k in ("id", "title", "description", "updated_at"))
    return hashlib.sha256(s.encode()).hexdigest()[:8]


def _issues(res: Any) -> list[dict]:
    if isinstance(res, dict):
        res = res.get("issues", [])
    return list(res or [])


class Bridge:
    def __init__(self, channel: Channel, br: Callable[..., Any], owner: str, state_path: str | Path,
                 campaigns_dir: str | Path | None = None, run: Callable[[list[str]], str] | None = None,
                 actor: str = "channels"):
        self.ch, self.br, self.owner, self.actor = channel, br, owner, actor
        self.state_path = Path(state_path)
        self.campaigns_dir = Path(campaigns_dir) if campaigns_dir else None
        self.run = run
        self.state = self._load()

    # -- state --------------------------------------------------------------
    def _load(self) -> dict:
        try:
            s = _json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            s = {}
        for k in ("gates", "refs", "prompts"):
            s.setdefault(k, {})
        return s

    def _save(self) -> None:
        for k in ("refs", "prompts"):   # bound growth
            d = self.state[k]
            for old in list(d)[:-500]:
                del d[old]
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(_json.dumps(self.state, indent=1))
        os.replace(tmp, self.state_path)

    # -- gates --------------------------------------------------------------
    def open_gates(self) -> list[dict]:
        return _issues(self.br("list", "--type", "gate", "--status", "open", "--assignee", self.owner))

    def _get(self, gid: str) -> dict | None:
        try:
            res = self.br("show", gid)
        except BrError:
            return None
        res = res[0] if isinstance(res, list) and res else res
        return res if isinstance(res, dict) else None

    def _cb(self, gid: str, verb: str, h: str) -> str:
        return f"g:{gid}:{verb}:{h}"

    def _send_gate(self, g: dict) -> None:
        h = gate_hash(g)
        desc = (g.get("description") or "").strip()
        text = f"Gate {g['id']}\n{g.get('title', '')}" + (f"\n\n{desc}" if desc else "")
        acts = [Action(self._cb(g["id"], "a", h), "Approve"), Action(self._cb(g["id"], "r", h), "Revise")]
        if any(len(a.id.encode()) > MAX_CB for a in acts):
            log.warning("gate id %s too long for button data; sending without buttons", g["id"])
            ref = self.ch.send(text + f"\n\n(id too long for buttons; run: br close {g['id']} --reason \"approved: ...\")")
        else:
            ref = self.ch.send(text, acts)
        self.state["gates"][g["id"]] = h
        self.state["refs"][ref] = g["id"]

    def push_gates(self, force: bool = False) -> int:
        gates = self.open_gates()
        sent = 0
        for g in gates:
            if force or self.state["gates"].get(g["id"]) != gate_hash(g):
                self._send_gate(g)
                sent += 1
        live = {g["id"] for g in gates}
        for gid in [k for k in self.state["gates"] if k not in live]:
            del self.state["gates"][gid]
        self._save()
        return sent

    # -- replies ------------------------------------------------------------
    def handle(self, r: Reply) -> None:
        try:
            if r.kind == "action":
                self._action(r)
            else:
                self._text(r)
        except BrError as e:
            self.ch.send(f"br error: {e}", ref=r.ref)
        except Exception as e:  # noqa: BLE001 - one bad reply must not kill the serve loop
            log.exception("handling reply failed")
            self.ch.send(f"error: {type(e).__name__}", ref=r.ref)
        self._save()

    def _stale(self, r: Reply) -> None:
        self.ch.ack(r, "gate changed")
        self.ch.send("This gate changed, see the new message.", ref=r.ref)

    def _action(self, r: Reply) -> None:
        m = re.fullmatch(r"g:(.+):([ar]):([0-9a-f]{8})", r.payload)
        if not m:
            self.ch.ack(r, "unknown action")
            return
        gid, verb, h = m.groups()
        g = self._get(gid)
        if not g or g.get("status") != "open" or gate_hash(g) != h:
            return self._stale(r)
        if verb == "a":
            self.br("close", gid, "--reason", "approved: via telegram", json=False)
            self.state["gates"].pop(gid, None)
            self.ch.ack(r, "approved")
            self.ch.send(f"Approved {gid}.", ref=r.ref)
        else:
            self.ch.ack(r, "send your revision")
            ref = self.ch.send(f"Revise {gid}: reply to this message with what should change.", ref=r.ref, force_reply=True)
            self.state["prompts"][ref] = {"gate": gid, "hash": h}

    def _text(self, r: Reply) -> None:
        t = r.payload.strip()
        if t.startswith("/"):
            return self._command(t, r)
        p = self.state["prompts"].get(r.ref or "")
        if p:
            g = self._get(p["gate"])
            if not g or g.get("status") != "open" or gate_hash(g) != p["hash"]:
                del self.state["prompts"][r.ref]
                self.ch.send("This gate changed, see the new message.", ref=r.ref)
                return
            self.br("close", p["gate"], "--reason", f"revise: {t}", json=False)
            del self.state["prompts"][r.ref]
            self.state["gates"].pop(p["gate"], None)
            self.ch.send(f"Closed {p['gate']} with revise.", ref=r.ref)
            return
        tid = self.state["refs"].get(r.ref or "")
        if tid:
            self.br("comments", "add", tid, "--actor", self.actor, "--message", f"[via telegram] {t}", json=False)
            self.ch.send(f"Comment added to {tid}.", ref=r.ref)
            return
        self.ch.send("Reply to a gate message to comment on it, or /help.")

    def _command(self, t: str, r: Reply) -> None:
        cmd, _, arg = t.partition(" ")
        cmd = cmd.split("@", 1)[0].lower()
        arg = arg.strip()
        if cmd == "/help" or cmd == "/start":
            self.ch.send(HELP)
        elif cmd == "/gates":
            if not self.push_gates(force=True):
                self.ch.send("No open gates.")
        elif cmd == "/status":
            self.ch.send(self._status())
        elif cmd == "/pause":
            self.ch.send(self._pause(arg))
        else:
            self.ch.send("Unknown command.\n" + HELP)

    def _status(self) -> str:
        if not self.run:
            return "status unavailable (no campaign runner configured)"
        try:
            rows = _json.loads(self.run(["campaign", "status", "--json"]) or "[]")
        except Exception as e:  # noqa: BLE001
            return f"campaign status unavailable: {str(e)[:200]}"
        if not rows:
            return "no campaigns"
        out = []
        for c in rows:
            out.append(f"{c['id']}  {c['status']}")
            out += [f"  {e}  {s}" for e, s in c.get("items", {}).items()]
        return "\n".join(out)

    def _pause(self, cid: str) -> str:
        if not cid or not ID_RE.match(cid):
            return "usage: /pause <campaign-id>"
        if not self.campaigns_dir or not (self.campaigns_dir / cid).is_dir():
            return f"no such campaign: {cid}"
        (self.campaigns_dir / cid / "PAUSE").write_text("paused via telegram\n")
        return f"Paused {cid}."

    def step(self) -> int:
        """One poll cycle: handle replies; returns the number handled."""
        rs = self.ch.poll()
        for r in rs:
            self.handle(r)
        return len(rs)
