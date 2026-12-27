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
- `env_files` are read-only under `/sandbox/env` and linked into `/work`. Results go to `/results`, kept
  under `~/.heliograph/sandbox/results/` after teardown. Where container root is squashed (NFS), the results directory gets group
  write and setgid, and what the sandbox wrote stays owned by `nobody` with your group. A file it creates with
  a private mode (600) is readable to you only after teardown.
- SSH runs over `docker exec`; no port is opened unless the profile lists `ports`,
  which `up` forwards from 127.0.0.1. The image is extended with `openssh-server` (needs apt or apk).
- `limits.minutes` bounds `up` as a whole. A sandbox you start with `up` then stays until `down`; one used through
  `Sandbox` also ends itself after that time.

- `gpus: all` (or a number) gives the container that runs your commands NVIDIA GPUs (`docker run --gpus`); the
  image build and helper containers get none. Off by default, and `gpus: 0` turns it off in a profile that extends
  one with GPUs. The host needs the NVIDIA Container Toolkit; `up` fails if Docker cannot provide the GPUs. An image
  that sets `NVIDIA_VISIBLE_DEVICES` still gets none without this key, unless the host's default Docker runtime is
  `nvidia`. GPUs are shared with the host and other sandboxes; `limits` does not cover GPU memory or time.
- `data` entries are mounted read-only (`mode: ro`) or copied in (`mode: copy`); secrets are refused.
- `data` and `env_files` sources are read on the host as you and streamed in, so mode 600 files that container root
  cannot read (NFS root squash) work. Host permissions are never changed; ownership, ACLs and xattrs are not carried
  over, so files are owned by root inside. `ro` data and `env_files` are read-only in the sandbox (a bind mount if
  everything is world-readable, otherwise a per-instance Docker volume removed with the sandbox; a volume is a
  snapshot, so later host changes do not show).
- `data` may name `.claude/agents`, `.claude/roles` and `.claude/dispatch-logs` (or paths under them). `.claude`
  itself, anything else under it and every other secret name are refused, also through symlinks or when nested inside
  a listed directory.
- `image: heliograph/browser` is built from `images/browser` (Playwright, Chromium, PyYAML,
  FastAPI, uvicorn, Jinja2, httpx and pytest; a large download).

## Container backend limits

- `network.allow` accepts `[]` (no network) or `["*"]` (Docker bridge, which also reaches services on the host).
  Per-host lists are refused. With `[]`, `build` cannot download anything, so dependencies must be in the image.
- `limits.disk` needs a storage driver with quotas (overlay2 on XFS with pquota). Elsewhere it is **not enforced**;
  a warning is printed and `Instance.unenforced` lists it.
- The `vm` backend is not implemented.
