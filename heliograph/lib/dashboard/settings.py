"""Who may reach the dashboard: the bind, the allowed Host names and the login (.heliograph/dashboard.yaml)."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import sys
from pathlib import Path
from urllib.parse import urlsplit


def load(meta) -> dict:
    f = Path(meta) / ".heliograph" / "dashboard.yaml"
    if f.exists():
        import yaml
        try:
            doc = yaml.safe_load(f.read_text()) or {}
            if isinstance(doc, dict):
                return doc
            raise ValueError("not a mapping")
        except Exception as e:  # noqa: BLE001 - a bad file falls back to the loopback default
            print(f"dashboard.yaml ignored: {e}", file=sys.stderr)
    return {}


def bind(meta) -> tuple[str, int]:
    """`bind: host:port` in .heliograph/dashboard.yaml; default 127.0.0.1:7340."""
    host, port = "127.0.0.1", 7340
    value = str(load(meta).get("bind") or "")
    if value:
        try:
            h, _, p = value.rpartition(":")
            host, port = h.strip("[]") or host, int(p)
        except ValueError as e:
            print(f"dashboard.yaml bind ignored: {e}", file=sys.stderr)
    return host, port


def loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


class Settings:
    COOKIE = "heliograph_session"

    def __init__(self, meta):
        cfg = load(meta)
        host = bind(meta)[0].lower()
        self.hosts = {"127.0.0.1", "localhost", "::1", host}
        try:
            public = urlsplit(str(cfg.get("public_url") or "")).hostname
        except ValueError:
            public = None
        if public:
            self.hosts.add(public.lower())
        # login is required whenever the bind is not loopback, whatever address a request comes from
        self.login = not loopback(host)
        self.token = self.session = ""
        if self.login:
            auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
            name = auth.get("token_file")
            path = Path(str(name)).expanduser() if name else None
            try:
                self.token = (path if path.is_absolute() else Path(meta) / path).read_text().strip() if path else ""
            except (OSError, UnicodeError):
                self.token = ""
            if not self.token:
                raise ValueError(f"bind {host} is not loopback: set auth.token_file in .heliograph/dashboard.yaml "
                                 "to a file that holds a token")
            # minor choice: the cookie is derived from the token, so it survives a restart and ends with the token
            self.session = hmac.new(self.token.encode(), b"heliograph-dashboard", hashlib.sha256).hexdigest()

    def host_allowed(self, header: str) -> bool:
        """`name` or `name:port`; an IPv6 name is in brackets."""
        header = header.lower()
        if header.startswith("["):
            name, sep, port = header[1:].partition("]")
            if not sep or (port and not port.startswith(":")):
                return False
            port = port[1:]
        else:
            name, _, port = header.partition(":")
        return name in self.hosts and all(c in "0123456789" for c in port)

    def token_ok(self, token: str) -> bool:
        return hmac.compare_digest(token.encode("utf-8", "replace"), self.token.encode())

    def cookie_ok(self, cookie: str | None) -> bool:
        return hmac.compare_digest((cookie or "").encode("utf-8", "replace"), self.session.encode())
