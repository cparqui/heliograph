"""Feature charter (features/<id>/charter.yaml + protected/): validation and the hashes gate:charter approves."""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path, PurePosixPath

import yaml

from sandbox import config as sandbox_config

REQUIRED = {"goal", "repos", "acceptance", "stop"}
KEYS = REQUIRED | {"metrics", "off_limits", "decisions", "explore", "usage", "coverage", "design"}
NOT_BUILT = "not in this build"
_REPO = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


class CharterError(ValueError):
    pass


def _need(ok: object, why: str) -> None:
    if not ok:
        raise CharterError(why)


def _count(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _files(feature: Path) -> list[Path]:
    """charter.yaml and every file under protected/. Symlinks are refused: their hash would not pin the content."""
    charter, protected = feature / "charter.yaml", feature / "protected"
    found = sorted(protected.rglob("*"))
    for p in (feature.parent, feature, charter, protected, *found):
        _need(not p.is_symlink(), f"symlink not allowed in a charter: {p}")
    _need(charter.is_file(), f"missing {charter}")
    files = [p for p in found if p.is_file()]
    _need(files, f"no files under {protected}")
    return [charter, *files]


def _sandbox_text(repo: Path) -> str:
    p = subprocess.run(["git", "-C", str(repo), "show",
                        f"{sandbox_config.DEFAULT_REF}:{sandbox_config.CONFIG_PATH}"], capture_output=True, text=True)
    _need(p.returncode == 0, f"cannot read {sandbox_config.CONFIG_PATH} on main of {repo}: {p.stderr.strip()}")
    return p.stdout


def _read(feature: Path) -> dict:
    try:
        doc = yaml.safe_load((feature / "charter.yaml").read_text())
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise CharterError(f"charter.yaml is not valid YAML: {e}") from e
    _need(isinstance(doc, dict), "charter.yaml must be a mapping")
    return doc


def profiles(spec: dict) -> list[str]:
    """`sandbox:` is one profile name or a list of them."""
    v = spec.get("sandbox")
    return [v] if isinstance(v, str) else v


def _repos(doc: dict, meta: Path) -> dict[str, list[str]]:
    repos = doc.get("repos")
    _need(isinstance(repos, dict) and repos, "repos must be a non-empty mapping")
    for name, spec in repos.items():
        _need(isinstance(name, str) and _REPO.match(name), f"repos: bad repo name {name!r}")
        _need((meta / name / ".git").exists(), f"repos: {meta / name} is not a git repo")
        names = profiles(spec) if isinstance(spec, dict) and {"sandbox"} <= set(spec) <= {"sandbox", "real"} else None
        _need(isinstance(names, list) and names and all(isinstance(n, str) and n for n in names),
              f"repos.{name} must be {{sandbox: <profile> or [<profile>, ...]}} (and may set real)")
        _need("real" not in spec or spec["real"] in names, f"repos.{name}.real must be one of its sandbox profiles")
    return {name: profiles(spec) for name, spec in repos.items()}


def real_profiles(doc: dict) -> dict[str, str]:
    """repo -> its profile with real data, for the repos that declare one."""
    return {name: spec["real"] for name, spec in doc["repos"].items() if "real" in spec}


def items(doc: dict) -> list[dict]:
    """The coverage table, numbered from 1: {n, item, cases}; `cases` is empty for an item not in this build."""
    out = []
    for n, c in enumerate(doc.get("coverage", []), 1):
        cases = [] if c["case"] == NOT_BUILT else c["case"] if isinstance(c["case"], list) else [c["case"]]
        out.append({"n": n, "item": c["item"].strip(), "cases": cases})
    return out


def _coverage(doc: dict, meta: Path, ids: set[str]) -> None:
    if "coverage" in doc:
        _need(isinstance(doc["coverage"], list) and doc["coverage"], "coverage must be a non-empty list")
    for c in doc.get("coverage", []):
        _need(isinstance(c, dict) and set(c) == {"item", "case"} and isinstance(c["item"], str) and c["item"].strip(),
              f"coverage entries need a text item and a case: {c!r}")
        case = c["case"]
        if case == NOT_BUILT:
            continue
        case = case if isinstance(case, list) else [case]
        _need(case and all(isinstance(i, str) and i in ids for i in case),
              f"coverage {c['item']!r}: case must be acceptance ids or {NOT_BUILT!r}, got {c['case']!r}")
    design = doc.get("design", [])
    _need(isinstance(design, list), "design must be a list")
    for d in design:
        p = PurePosixPath(str(d))
        _need(not p.is_absolute() and ".." not in p.parts and (meta / p).is_file(),
              f"design: not a file in the meta repo: {d!r}")


def cell(text: str) -> str:
    """Text made safe for one cell of a markdown table."""
    return " ".join(str(text).split()).replace("|", "\\|")


def target(case: dict, repos: dict[str, list[str]]) -> tuple[str | None, str | None]:
    """(repo, profile) a case runs in; None where it is missing, unknown or ambiguous."""
    repo = case.get("repo") or (next(iter(repos)) if len(repos) == 1 else None)
    if repo not in repos:
        return None, None
    profile = case.get("profile") or (repos[repo][0] if len(repos[repo]) == 1 else None)
    return repo, profile if profile in repos[repo] else None


def validate(feature: Path, meta: Path) -> dict:
    """The parsed charter, or CharterError saying what is wrong."""
    _files(feature)
    doc = _read(feature)
    _need(not set(doc) - KEYS, f"unknown keys {sorted(map(str, set(doc) - KEYS))}")
    _need(not REQUIRED - set(doc), f"missing keys {sorted(REQUIRED - set(doc))}")
    _need(isinstance(doc["goal"], str) and doc["goal"].strip(), "goal must be text")
    repos = _repos(doc, meta)
    for name, names in repos.items():
        for profile in names:
            try:
                sandbox_config.parse(_sandbox_text(meta / name), profile)
            except sandbox_config.ConfigError as e:
                raise CharterError(f"repos.{name}: {e}") from e

    cases = doc["acceptance"]
    _need(isinstance(cases, list) and cases, "acceptance must be a non-empty list")
    seen: set[str] = set()
    for c in cases:
        _need(isinstance(c, dict) and {"id", "behaviour", "check"} <= set(c) <= {"id", "behaviour", "check", "repo", "profile"}
              and all(isinstance(v, str) and v.strip() for v in c.values()),
              f"acceptance entries need text id, behaviour and check: {c!r}")
        _need(c["id"] not in seen, f"acceptance id {c['id']} is repeated")
        seen.add(c["id"])
        repo, profile = target(c, repos)
        _need(repo, f"acceptance {c['id']}: name its repo (one of {sorted(repos)})")
        _need(profile, f"acceptance {c['id']}: name its profile (one of {repos[repo]})")
        p = PurePosixPath(c["check"])
        _need(p.parts[:1] == ("protected",) and ".." not in p.parts and (feature / p).is_file(),
              f"acceptance {c['id']}: check must be a file under protected/, got {c['check']!r}")

    _coverage(doc, meta, seen)

    stop = doc["stop"]
    keys = {"plateau_rounds", "quiet_rounds"}
    _need(isinstance(stop, dict) and keys <= set(stop) <= keys | {"max_rounds", "minor_rounds"} and all(map(_count, stop.values())),
          f"stop must set {sorted(keys)} (and may set max_rounds, minor_rounds) to positive integers")
    explore = doc.get("explore", {})
    _need(isinstance(explore, dict) and set(explore) <= {"max_probes", "patience"} and all(map(_count, explore.values())),
          "explore takes max_probes and patience, positive integers")
    for key in ("metrics", "off_limits", "decisions"):
        _need(isinstance(doc.get(key, []), list), f"{key} must be a list")
    for m in doc.get("metrics", []):
        _need(isinstance(m, dict) and {"name", "by", "values"} <= set(m) <= {"name", "by", "values", "max", "measured_on"}
              and isinstance(m["name"], str) and isinstance(m["by"], list) and isinstance(m["values"], list)
              and isinstance(m.get("max", {}), dict), f"metrics entries need name, by, values (and max, measured_on): {m!r}")
        if "measured_on" in m:
            real = real_profiles(doc)
            _need(m["measured_on"] == "real" and any(real.get(r) == p for r, p in (target(c, repos) for c in cases)),
                  f"metrics {m['name']}: `measured_on: real` needs a repo with `real:` and an acceptance case in that profile")
    _need(isinstance(doc.get("usage", {}), dict), "usage must be a mapping")
    return doc


def hashes(feature: Path, meta: Path) -> dict[str, str]:
    """sha256 of charter.yaml, each protected/ file and each repo's sandbox config on main."""
    out = {p.relative_to(feature).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in _files(feature)
           if p.relative_to(feature).parts[:2] != ("protected", "found")}  # QA adds these; state.json pins them
    for name in _repos(_read(feature), meta):
        out[f"sandbox:{name}"] = hashlib.sha256(_sandbox_text(meta / name).encode()).hexdigest()
    return out
