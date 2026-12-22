"""Telegram Bot API channel: HTTPS long-polling getUpdates (no webhook, no inbound port)."""
from __future__ import annotations

import json
import logging
import os
import stat
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from .base import Action, Channel, Reply, clip

log = logging.getLogger("channels.telegram")
API = "https://api.telegram.org"
TOKEN_ENV = "HELIOGRAPH_TELEGRAM_TOKEN"

# transport(method, payload, timeout_s) -> parsed "result"; raises TelegramError. Never sees/returns the token.
Transport = Callable[[str, dict, float], object]


class TelegramError(RuntimeError):
    pass


class ConfigError(RuntimeError):
    pass


def load_token(cfg: dict, env: dict | None = None) -> str:
    """Token from env (``token_env`` or HELIOGRAPH_TELEGRAM_TOKEN) or ``token_file``."""
    env = os.environ if env is None else env
    tok = env.get(cfg.get("token_env") or TOKEN_ENV, "").strip()
    if tok:
        return tok
    tf = cfg.get("token_file")
    if tf:
        p = Path(tf).expanduser()
        try:
            mode = p.stat().st_mode
            tok = p.read_text().strip()
        except OSError as e:
            raise ConfigError(f"cannot read token_file {p}: {e.strerror}") from None
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            log.warning("token file %s is group/world accessible (mode %o); run: chmod 600 %s",
                        p, stat.S_IMODE(mode), p)
        if tok:
            return tok
    raise ConfigError(f"no Telegram bot token: set ${cfg.get('token_env') or TOKEN_ENV} or token_file in channels.yaml")


def _multipart(fields: dict, doc: tuple[str, str]) -> tuple[bytes, str]:
    bnd = "hg" + os.urandom(8).hex()
    parts = [f'--{bnd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    name = doc[0].replace('"', "").replace("\r", "").replace("\n", "")
    parts.append(f'--{bnd}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
                 f'Content-Type: text/plain; charset=utf-8\r\n\r\n'.encode() + doc[1].encode() + b"\r\n")
    parts.append(f"--{bnd}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={bnd}"


def urllib_transport(token: str) -> Transport:
    def call(method: str, payload: dict, timeout: float):
        doc = payload.get("document") if method == "sendDocument" else None
        if isinstance(doc, tuple):   # (filename, text): multipart upload
            data, ctype = _multipart({k: v for k, v in payload.items() if k != "document"}, doc)
        else:
            data, ctype = json.dumps(payload).encode(), "application/json"
        req = urllib.request.Request(f"{API}/bot{token}/{method}", data=data, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:   # str(e) / e.url would carry the token-bearing URL: build our own message
            raise TelegramError(f"{method}: HTTP {e.code}") from None
        except Exception as e:                # URLError, timeouts, bad JSON
            raise TelegramError(f"{method}: {type(e).__name__}") from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {str(body.get('description', 'error'))[:200]}")
        return body.get("result")
    return call


def _keyboard(actions) -> dict:
    btns = [{"text": a.label, "url": a.url} if a.url else {"text": a.label, "callback_data": a.id} for a in actions]
    rows: list[list[dict]] = []
    pair = False      # the last row is a single narrow button that can take a neighbour
    for a, b in zip(actions, btns):
        if pair and not a.wide:
            rows[-1].append(b)
            pair = False
        else:
            rows.append([b])
            pair = not a.wide
    return {"inline_keyboard": rows}


def _ref(chat, mid) -> str:
    return f"{chat}:{mid}"


class Telegram(Channel):
    def __init__(self, transport: Transport, allowed_chats, offset_path: str | Path, poll_timeout: int = 30):
        if not allowed_chats:
            raise ConfigError("allowed_chats is empty: refusing to run a bot that talks to nobody (or everybody)")
        self.call = transport
        self.allowed = [str(c) for c in allowed_chats]
        self.offset_path = Path(offset_path)
        self.poll_timeout = poll_timeout
        self.ignored = 0   # updates from chats outside the allowlist

    # -- offset -------------------------------------------------------------
    def _offset(self) -> int:
        try:
            return int(self.offset_path.read_text().strip())
        except (OSError, ValueError):
            return 0

    def _save_offset(self, n: int) -> None:
        self.offset_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.offset_path.with_suffix(".tmp")
        tmp.write_text(str(n))
        os.replace(tmp, self.offset_path)

    # -- send ---------------------------------------------------------------
    def send(self, text, actions=None, ref=None, force_reply=False):
        first = None
        for chat in self.allowed:
            body: dict = {"chat_id": chat, "text": clip(text)}
            if actions:
                body["reply_markup"] = _keyboard(actions)
            elif force_reply:
                body["reply_markup"] = {"force_reply": True, "selective": True}
            if ref and ref.split(":", 1)[0] == chat:
                body["reply_to_message_id"] = int(ref.split(":", 1)[1])
            res = self.call("sendMessage", body, 30) or {}
            first = first or _ref(chat, res.get("message_id", 0))
        return first

    def send_document(self, filename, text, ref=None):
        first = None
        for chat in self.allowed:
            body: dict = {"chat_id": chat, "document": (filename, text)}
            if ref and ref.split(":", 1)[0] == chat:
                body["reply_to_message_id"] = int(ref.split(":", 1)[1])
            res = self.call("sendDocument", body, 60) or {}
            first = first or _ref(chat, res.get("message_id", 0))
        return first

    def edit(self, ref, text, actions=None):
        chat, _, mid = ref.partition(":")
        body = {"chat_id": chat, "message_id": int(mid), "text": clip(text),
                "reply_markup": _keyboard(actions) if actions else {"inline_keyboard": []}}
        try:
            self.call("editMessageText", body, 30)
        except TelegramError as e:
            log.warning("editMessageText failed: %s", e)
            return self.send(text, actions)
        return ref

    def ack(self, reply, text=""):
        cid = reply.meta.get("callback_id")
        if cid:
            body = {"callback_query_id": cid}
            if text:
                body["text"] = text[:200]
            try:
                self.call("answerCallbackQuery", body, 10)
            except TelegramError as e:
                log.warning("answerCallbackQuery failed: %s", e)

    # -- poll ---------------------------------------------------------------
    def poll(self):
        updates = self.call("getUpdates", {"offset": self._offset(), "timeout": self.poll_timeout,
                                           "allowed_updates": ["message", "callback_query"]},
                            self.poll_timeout + 15) or []
        out: list[Reply] = []
        top = None
        for u in updates:
            top = max(top or 0, u["update_id"])
            r = self._convert(u)
            if r:
                out.append(r)
        if top is not None:
            self._save_offset(top + 1)
        return out

    def _convert(self, u: dict) -> Reply | None:
        cq = u.get("callback_query")
        msg = (cq or {}).get("message") if cq else u.get("message")
        chat = str(((msg or {}).get("chat") or {}).get("id", ""))
        if chat not in self.allowed:
            self.ignored += 1
            log.warning("ignored update %s from non-allowlisted chat %s (total ignored: %d)",
                        u.get("update_id"), chat or "?", self.ignored)
            if cq:   # stop the client spinner without revealing anything
                self.ack(Reply("action", "", meta={"callback_id": cq.get("id")}))
            return None
        if cq:
            return Reply("action", cq.get("data", ""), chat, _ref(chat, msg["message_id"]), {"callback_id": cq.get("id")})
        text = msg.get("text")
        if not text:
            return None
        rt = msg.get("reply_to_message")
        return Reply("text", text, chat, _ref(chat, rt["message_id"]) if rt else None)
