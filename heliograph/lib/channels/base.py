"""Channel abstraction: transport-neutral send/poll plus a file/stdout channel for dev and tests."""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_TEXT = 3500


@dataclass(frozen=True)
class Action:
    id: str       # opaque callback payload (<= 64 bytes for Telegram); empty for URL buttons
    label: str
    url: str | None = None   # URL button: opens a link, sends nothing back
    wide: bool = False       # long label: give the button its own row


@dataclass
class Reply:
    kind: str                 # "action" | "text"
    payload: str              # action id, or the text typed by the user
    sender: str = ""          # channel-specific sender (chat id)
    ref: str | None = None    # action: ref of the message carrying the button; text: ref of the message replied to
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in ("action", "text"):
            raise ValueError(f"bad reply kind {self.kind!r}")


def clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Channel:
    def send(self, text: str, actions: list[Action] | None = None, ref: str | None = None,
             force_reply: bool = False) -> str:
        """Send ``text`` (with optional buttons). ``ref`` = message to reply to. Returns the new message ref."""
        raise NotImplementedError

    def send_document(self, filename: str, text: str, ref: str | None = None) -> str:
        """Send ``text`` as a file called ``filename``. Default: a message (clipped)."""
        return self.send(f"{filename}\n\n{text}", ref=ref)

    def poll(self) -> list[Reply]:
        raise NotImplementedError

    def edit(self, ref: str, text: str, actions: list[Action] | None = None) -> str:
        """Replace the text/buttons of message ``ref``. Default: send a new message."""
        return self.send(text, actions)

    def ack(self, reply: Reply, text: str = "") -> None:
        """Acknowledge a button press (clears the client spinner). Optional."""


class FileChannel(Channel):
    """Writes messages to ``out`` (path, or stdout when None); reads replies as JSON lines from ``inbox``."""

    def __init__(self, out: str | Path | None = None, inbox: str | Path | None = None):
        self.out = Path(out) if out else None
        self.inbox = Path(inbox) if inbox else None
        self._n = 0
        self._pos = 0
        self.acks: list[tuple[str, str]] = []

    def send(self, text, actions=None, ref=None, force_reply=False):
        self._n += 1
        mid = f"f{self._n}"
        rec = {"ref": mid, "text": clip(text), "actions": [{"id": a.id, "label": a.label, "url": a.url} for a in actions or []],
               "reply_to": ref, "force_reply": force_reply}
        if self.out:
            with self.out.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        else:
            btn = "".join(f"\n  [{a.label}] {a.id}" for a in actions or [])
            sys.stdout.write(f"[{mid}] {clip(text)}{btn}\n")
            sys.stdout.flush()
        return mid

    def send_document(self, filename, text, ref=None):
        self._n += 1
        mid = f"f{self._n}"
        rec = {"ref": mid, "document": filename, "text": text, "actions": [], "reply_to": ref}
        if self.out:
            with self.out.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        else:
            sys.stdout.write(f"[{mid}] (document {filename}, {len(text)} chars)\n")
        return mid

    def edit(self, ref, text, actions=None):
        self._n += 1
        mid = f"f{self._n}"
        rec = {"ref": mid, "edit_of": ref, "text": clip(text),
               "actions": [{"id": a.id, "label": a.label, "url": a.url} for a in actions or []]}
        if self.out:
            with self.out.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        else:
            sys.stdout.write(f"[{mid}] (edit {ref}) {clip(text)}\n")
        return ref

    def poll(self):
        if not self.inbox or not self.inbox.exists():
            return []
        data = self.inbox.read_bytes()[self._pos:]
        self._pos += len(data)
        out = []
        for line in data.decode().splitlines():
            if line.strip():
                d: dict[str, Any] = json.loads(line)
                out.append(Reply(d["kind"], d["payload"], d.get("sender", "file"), d.get("ref")))
        return out

    def ack(self, reply, text=""):
        self.acks.append((reply.payload, text))
