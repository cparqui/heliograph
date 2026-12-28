"""channels CLI: serve | send | gates"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from .base import FileChannel, clip
from .bridge import Bridge, default_br, default_run
from .telegram import ConfigError, Telegram, TelegramError, load_token, urllib_transport


def project_root() -> Path:
    if os.environ.get("HELIOGRAPH_META_REPO"):
        return Path(os.environ["HELIOGRAPH_META_REPO"]).resolve()
    return Path.cwd()


def load_config(project: Path) -> dict:
    p = project / ".heliograph" / "channels.yaml"
    if not p.exists():
        return {}
    text = p.read_text()
    try:
        import yaml
        return yaml.safe_load(text) or {}
    except ImportError:   # flat `key: value` / `key: [a, b]` / `- item` fallback
        cfg: dict = {}
        key = None
        for line in text.splitlines():
            line = line.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            if line.lstrip().startswith("- ") and key:
                cfg.setdefault(key, []).append(line.lstrip()[2:].strip().strip("'\""))
            elif ":" in line:
                key, _, v = line.partition(":")
                key, v = key.strip(), v.strip().strip("'\"")
                if v.startswith("["):
                    cfg[key] = [x.strip().strip("'\"") for x in v.strip("[]").split(",") if x.strip()]
                else:
                    cfg[key] = v or None
        return cfg


def build_channel(name: str, cfg: dict, project: Path):
    state_dir = project / ".heliograph"
    if name == "telegram":
        return Telegram(urllib_transport(load_token(cfg)), cfg.get("allowed_chats") or [], state_dir / "telegram.offset")
    if name == "file":
        return FileChannel(cfg.get("out"), cfg.get("inbox"))
    raise ConfigError(f"unknown channel {name!r}")


def resolve_initiatives(cfg: dict, project: Path) -> list[str]:
    """`initiatives` key, else the `initiative:` of each .heliograph/campaign*.yaml; refuse if neither exists."""
    v = cfg.get("initiatives")
    if isinstance(v, str):
        v = [v]
    if v:
        return [str(x) for x in v]
    found: list[str] = []
    try:
        import yaml
        for p in sorted((project / ".heliograph").glob("campaign*.yaml")):
            try:
                v = (yaml.safe_load(p.read_text()) or {}).get("initiative")
            except Exception:  # noqa: BLE001
                continue
            for i in v if isinstance(v, list) else [v]:
                if i and str(i) not in found:
                    found.append(str(i))
    except ImportError:
        pass
    if not found:
        raise ConfigError("initiatives missing in .heliograph/channels.yaml and no initiative found in "
                          ".heliograph/campaign*.yaml; set `initiatives: [<slug>, ...]` (or [\"*\"] for everything)")
    return found


def build_bridge(ch, cfg: dict, project: Path) -> Bridge:
    owner = cfg.get("owner")
    if not owner:
        raise ConfigError("owner missing in .heliograph/channels.yaml")
    cdir = project / (cfg.get("campaigns_dir") or "campaigns")
    return Bridge(ch, default_br(project), owner, project / ".heliograph" / "channels-state.json",
                  campaigns_dir=cdir, run=default_run(project), meta=project,
                  initiatives=resolve_initiatives(cfg, project))


def main(argv: list[str] | None = None, channel=None, bridge=None) -> int:
    ap = argparse.ArgumentParser(prog="channels")
    ap.add_argument("--project", help="project root (default: $HELIOGRAPH_META_REPO or cwd)")
    ap.add_argument("--channel", help="override channel from config")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--channel", dest="channel", default=argparse.SUPPRESS, help="override channel from config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve", parents=[common], help="long-poll loop: push gates, handle replies")
    p.add_argument("--gate-interval", type=int, default=60, help="seconds between br gate scans")
    p.add_argument("--once", action="store_true", help="one poll cycle then exit")
    p = sub.add_parser("send", parents=[common], help="send a digest/notification (target of report.notify_cmd)")
    p.add_argument("--file", help="digest path; summary is read from stdin if piped, else from this file")
    sub.add_parser("gates", parents=[common], help="one pass: send new/changed open gates")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)
    project = Path(a.project).resolve() if a.project else project_root()
    cfg = load_config(project)
    try:
        ch = channel or build_channel(a.channel or cfg.get("channel") or "telegram", cfg, project)
        if a.cmd == "send":
            text = ""
            if not sys.stdin.isatty():
                text = sys.stdin.read().strip()
            if a.file and (not text):
                text = Path(a.file).read_text().strip()
            elif a.file:
                text += f"\n\n{a.file}"
            if not text:
                print("nothing to send", file=sys.stderr)
                return 1
            ch.send(clip(text))
            return 0
        b = bridge or build_bridge(ch, cfg, project)
        if a.cmd == "gates":
            print(f"sent {b.push_gates()} gate(s)")
            return 0
        last = 0.0
        backoff = 1
        while True:
            try:
                if time.monotonic() - last >= a.gate_interval or not last:
                    b.push_gates()
                    last = time.monotonic()
                b.step()
                backoff = 1
            except TelegramError as e:
                logging.getLogger("channels").warning("channel error: %s (retry in %ss)", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except Exception as e:  # noqa: BLE001 - e.g. br failure; keep serving
                logging.getLogger("channels").warning("loop error: %s (retry in %ss)", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            if a.once:
                return 0
    except (ConfigError, TelegramError) as e:
        print(f"channels: {e}", file=sys.stderr)
        return 2
