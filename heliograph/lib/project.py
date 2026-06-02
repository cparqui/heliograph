#!/usr/bin/env python3
"""project.py — heliograph project-addressing helpers (Python twin of project.sh).

Importable from sibling lib/ scripts (e.g. hindsight_admin.py) and runnable as a
small CLI so shell callers without bash can shell out:

    project.py project-slug [dir]
    project.py project-root [dir]
    project.py hindsight-api-url

The three helpers mirror project.sh exactly (same git plumbing, same URL
precedence) so the shell and Python layers never disagree. See design D3
§1 (slug), §2.1 (URL), §3.3 (root).
"""
import json
import os
import subprocess


def _git_common_dir(cwd=None):
    """Absolute path of the git common dir for cwd, or None outside a repo."""
    cwd = cwd or os.getcwd()
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse",
             "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    path = out.stdout.strip()
    return path or None


def project_slug(cwd=None):
    """Basename of the main repo working tree (worktree-resolving).

    Identical semantics to Hindsight's _resolve_project_name(resolveWorktrees=True);
    falls back to basename(cwd) outside a git repo.
    """
    cwd = cwd or os.getcwd()
    gcd = _git_common_dir(cwd)
    if gcd:
        return os.path.basename(os.path.dirname(gcd))
    return os.path.basename(os.path.abspath(cwd))


def project_root(cwd=None):
    """The main repo working tree (worktree-resolving), or None outside a repo."""
    cwd = cwd or os.getcwd()
    gcd = _git_common_dir(cwd)
    if gcd:
        return os.path.dirname(gcd)
    return None


def hindsight_api_url():
    """Hindsight REST base URL: env -> ~/.hindsight/claude-code.json -> localhost."""
    env = os.environ.get("HINDSIGHT_API_URL")
    if env:
        return env.rstrip("/")
    cfg = os.path.expanduser("~/.hindsight/claude-code.json")
    if os.path.isfile(cfg):
        try:
            with open(cfg) as f:
                d = json.load(f)
            url = (d.get("hindsightApiUrl") or "").rstrip("/")
            if url:
                return url
        except Exception:
            pass
    return "http://localhost:17006"


def _main(argv):
    cmds = {
        "project-slug": lambda: print(project_slug(argv[2] if len(argv) > 2 else None)),
        "project-root": lambda: print(project_root(argv[2] if len(argv) > 2 else None) or ""),
        "hindsight-api-url": lambda: print(hindsight_api_url()),
    }
    if len(argv) < 2 or argv[1] not in cmds:
        import sys
        sys.stderr.write(
            "usage: project.py {project-slug|project-root|hindsight-api-url} [dir]\n")
        return 2
    cmds[argv[1]]()
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv))
