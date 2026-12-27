"""Sandbox profiles from `.heliograph/sandbox.yaml`.

The file is always read from a git ref (the local `main` by default), never from the working tree, so code under
development cannot loosen its own sandbox. Anything not understood is an error.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import yaml

CONFIG_PATH = ".heliograph/sandbox.yaml"
DEFAULT_REF = "refs/heads/main"  # fully qualified: a tag called "main" must not win
BACKENDS = ("container", "vm")
COMMANDS = ("build", "up", "ready", "seed", "test", "down", "logs")
PROFILE_KEYS = {"extends", "backend", "image", "network", "limits", "env", "env_files", "ports", "data", "gpus",
                *COMMANDS}
LIMIT_DEFAULTS = {"cpus": 4, "memory": "8G", "disk": None, "minutes": 30}
_SIZE = re.compile(r"^[1-9]\d*[kKmMgG]$")
_ENV_KEY = re.compile(r"^[A-Za-z_]\w*$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/:@]*$")
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOST_PORT = re.compile(rf"({_LABEL}(?:\.{_LABEL})*):(\d{{1,5}})")
_NETWORK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    name: str
    backend: str
    image: str
    allow: tuple[str, ...] = ()
    limits: dict = field(default_factory=lambda: dict(LIMIT_DEFAULTS))
    env: dict = field(default_factory=dict)
    env_files: tuple[str, ...] = ()
    commands: dict = field(default_factory=dict)  # step -> argv
    ports: tuple[tuple[int, int], ...] = ()  # (host, sandbox), on 127.0.0.1 only
    data: tuple[dict, ...] = ()  # {from, to, mode: copy|ro}
    gpus: str = ""  # `docker run --gpus` value ("all" or a count); "" means no GPU
    docker: tuple[str, ...] = ()  # existing Docker networks to join
    hosts: tuple[tuple[str, int], ...] = ()  # (name, port) reachable except during build
    build_hosts: tuple[tuple[str, int], ...] = ()  # (name, port) reachable during build only


def _mapping(value, where: str, keys: set | None = None) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a mapping")
    if keys is not None and set(value) - keys:
        raise ConfigError(f"{where}: unknown keys {sorted(map(str, set(value) - keys))}")
    return value


def _strings(value, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where} must be a list of non-empty strings")
    return value


def _resolve(name: str, profiles: dict, seen: tuple = ()) -> dict:
    """Merge a profile over the one it extends. `limits` and `env` merge by key; everything else is replaced."""
    if name not in profiles:
        raise ConfigError(f"unknown profile {name!r}")
    if name in seen:
        raise ConfigError(f"extends cycle: {' -> '.join([*seen, name])}")
    raw = _mapping(profiles[name], f"profile {name!r}", PROFILE_KEYS)
    for key in ("limits", "env"):
        if key in raw:
            _mapping(raw[key], f"{name}.{key}", set(LIMIT_DEFAULTS) if key == "limits" else None)
    if "extends" not in raw:
        return dict(raw)
    out = _resolve(raw["extends"], profiles, (*seen, name))
    for key, value in raw.items():
        out[key] = {**out.get(key, {}), **value} if key in ("limits", "env") else value
    return out


def _ports(value, where: str) -> tuple:
    if not isinstance(value, list):
        raise ConfigError(f"{where} must be a list")
    out = []
    for v in value:
        m = re.fullmatch(r"(\d{1,5})(?::(\d{1,5}))?", str(v))
        pair = (int(m[1]), int(m[2] or m[1])) if m else (0, 0)
        if isinstance(v, bool) or not all(0 < n < 65536 for n in pair):
            raise ConfigError(f"{where}: {v!r} must be PORT or HOSTPORT:PORT (the address is always 127.0.0.1)")
        out.append(pair)
    return tuple(out)


def _data(value, where: str) -> tuple:
    if not isinstance(value, list):
        raise ConfigError(f"{where} must be a list")
    out = []
    for v in value:
        v = {"mode": "copy", **_mapping(v, where, {"from", "to", "mode"})}
        _strings([v.get("from"), v.get("to"), v["mode"]], f"{where} entries (from, to, mode)")
        if v["mode"] not in ("copy", "ro"):
            raise ConfigError(f"{where}: mode must be copy or ro")
        to = PurePosixPath("/work") / v["to"]
        if ".." in to.parts or str(to) in ("/", "/work") or "," in v["from"] + v["to"]:
            raise ConfigError(f"{where}: bad path {v['to']!r} or {v['from']!r}")
        out.append({**v, "to": str(to)})
    return tuple(out)


def _gpus(value, where: str) -> str:
    if value == "all":
        return value
    if type(value) is int and value >= 0:  # not bool: `gpus: yes` must not mean one GPU
        return str(value) if value else ""
    raise ConfigError(f"{where} must be 'all' or a number of GPUs (0 for none)")


def _hosts(value, where: str) -> tuple:
    out = []
    for v in _strings(value, where):
        m = _HOST_PORT.fullmatch(v.lower())
        # An address cannot be redirected to the gateway, only a name can; all-digit endings are addresses.
        if not m or not 0 < int(m[2]) < 65536 or m[1].rsplit(".", 1)[-1].isdigit() or m[1] == "localhost":
            raise ConfigError(f"{where}: {v!r} must be NAME:PORT (no wildcards, IP addresses or localhost)")
        out.append((m[1], int(m[2])))
    return tuple(dict.fromkeys(out))


def _network(value, where: str) -> dict:
    net = _mapping(value, where, {"allow", "docker", "hosts", "build_hosts"})
    allow = tuple(_strings(net.get("allow", []), f"{where}.allow"))
    docker = tuple(dict.fromkeys(_strings(net.get("docker", []), f"{where}.docker")))
    for n in docker:
        if not _NETWORK.match(n) or n in ("host", "none", "bridge", "default"):
            raise ConfigError(f"{where}.docker: {n!r} must be the name of a user-defined Docker network")
    hosts = _hosts(net.get("hosts", []), f"{where}.hosts")
    build_hosts = _hosts(net.get("build_hosts", []), f"{where}.build_hosts")
    if "*" in allow and (docker or hosts or build_hosts):
        raise ConfigError(f"{where}: allow ['*'] is unrestricted and cannot be combined with docker or host lists")
    return {"allow": allow, "docker": docker, "hosts": hosts, "build_hosts": build_hosts}


def _profile(name: str, raw: dict) -> Profile:
    backend = raw.get("backend", "container")
    if backend not in BACKENDS:
        raise ConfigError(f"{name}.backend must be one of {BACKENDS}")
    image = raw.get("image")
    if not isinstance(image, str) or not _IMAGE.match(image):
        raise ConfigError(f"{name}.image is required and must be an image reference")
    network = _network(raw.get("network", {}), f"{name}.network")
    limits = {**LIMIT_DEFAULTS, **raw.get("limits", {})}
    for key in ("cpus", "minutes"):
        v = limits[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < float("inf"):
            raise ConfigError(f"{name}.limits.{key} must be a positive number")
    for key in ("memory", "disk"):
        v = limits[key]
        if not (key == "disk" and v is None) and not (isinstance(v, str) and _SIZE.match(v)):
            raise ConfigError(f"{name}.limits.{key} must be a size such as 512M or 8G")
    env = raw.get("env", {})
    if not all(isinstance(k, str) and _ENV_KEY.match(k) and isinstance(v, (str, int, float)) for k, v in env.items()):
        raise ConfigError(f"{name}.env must map variable names to values")
    env_files = _strings(raw.get("env_files", []), f"{name}.env_files")
    for f in env_files:
        p = PurePosixPath(f)
        if p.is_absolute() or ".." in p.parts or not p.parts or "," in f:
            raise ConfigError(f"{name}.env_files: {f!r} must be a path inside the repo, without commas")
    ports = _ports(raw.get("ports", []), f"{name}.ports")
    data = _data(raw.get("data", []), f"{name}.data")
    gpus = _gpus(raw.get("gpus", 0), f"{name}.gpus")
    return Profile(ports=ports, data=data, gpus=gpus, name=name, backend=backend, image=image,
                   **network,
                   limits=limits, env={k: str(v) for k, v in env.items()}, env_files=tuple(env_files),
                   commands={s: _strings(raw[s], f"{name}.{s}") for s in COMMANDS if s in raw})


def parse(text: str, profile: str | None = None) -> Profile:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{CONFIG_PATH} is not valid YAML: {e}") from e
    doc = _mapping(doc, CONFIG_PATH, {"default", "profiles"})
    profiles = _mapping(doc.get("profiles"), "profiles")
    # Validate every profile, so a mistake in one shows up before the day it is picked.
    built = {name: _profile(name, _resolve(name, profiles)) for name in profiles}
    name = profile or doc.get("default")
    if name not in built:
        raise ConfigError(f"unknown profile {name!r}" if name else "no profile given and no default set")
    return built[name]


def load_profile(repo: str | Path, profile: str | None = None, ref: str = DEFAULT_REF) -> Profile:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{CONFIG_PATH}"], capture_output=True, text=True)
    if p.returncode != 0:
        raise ConfigError(f"cannot read {CONFIG_PATH} at {ref} in {repo}: {p.stderr.strip()}")
    return parse(p.stdout, profile)
