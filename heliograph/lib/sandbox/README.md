# sandbox

Disposable containers for building, running and testing a repo (see `designs/qa-loop/qa-loop.md`,
"Sandbox configuration", for the `.heliograph/sandbox.yaml` format).

```
PYTHONPATH=heliograph/lib python3 -m sandbox up --repo PATH [--ref COMMIT] [--profile NAME]
PYTHONPATH=heliograph/lib python3 -m sandbox down NAME
```

`up` deploys a commit (build, up, ready, seed), prints the SSH command and leaves the sandbox running.

From Python: `with Sandbox(repo, commit=...) as sb: sb.deploy(); sb.test()`.

## Behaviour to know about

- `sandbox.yaml` is read from the local `main` branch. Only committed files are copied to `/work` (no `.git`).
- `env_files` are mounted read-only under `/sandbox/env` and linked into `/work`. Results go to `/results`, kept
  under `~/.heliograph/sandbox/results/` after teardown.
- SSH runs over `docker exec`; no port is opened unless the profile lists `ports`,
  which `up` forwards from 127.0.0.1. The image is extended with `openssh-server` (needs apt or apk).
- `limits.minutes` bounds `up` as a whole. A sandbox you start with `up` then stays until `down`; one used through
  `Sandbox` also ends itself after that time.

- `data` entries are mounted read-only (`mode: ro`) or copied in (`mode: copy`); secrets are refused.
- `image: heliograph/browser` is built from `images/browser` (Playwright and Chromium; a large download).

## Container backend limits

- `network.allow` accepts `[]` (no network) or `["*"]` (Docker bridge, which also reaches services on the host).
  Per-host lists are refused. With `[]`, `build` cannot download anything, so dependencies must be in the image.
- `limits.disk` needs a storage driver with quotas (overlay2 on XFS with pquota). Elsewhere it is **not enforced**;
  a warning is printed and `Instance.unenforced` lists it.
- The `vm` backend is not implemented.
