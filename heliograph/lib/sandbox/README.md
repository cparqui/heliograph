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

## Network

Default deny. With nothing listed there is no network at all.

```yaml
network:
  docker: [myapp-db]            # existing Docker bridge networks to join
  hosts: [host.local:11434]     # reachable except during build (up, ready, seed, test, down)
  build_hosts: [pypi.org:443, files.pythonhosted.org:443]   # reachable during the build command only
```

- A listed `name:port` is forwarded by a gateway container that has that name inside the sandbox, so clients need no
  changes and TLS is end to end. Only TCP. No wildcards or IP addresses; list every name a tool contacts, redirect
  targets included (other package indexes often serve files from a second host).
- `host.local` and `host.docker.internal` mean the machine running Docker. A service there is reached through
  Docker's host gateway, so it must listen on that address or on 0.0.0.0, not only on 127.0.0.1, and a host
  firewall must allow containers to reach it.
- `docker` joins the network itself: **every port of every container on it is reachable**, not only the database
  you had in mind. The network's way to the internet and to the host is cut off inside the sandbox.
- A listed sandbox runs without `NET_RAW` (so no `ping`) and without IPv6, and resolves only listed names and
  containers on the joined networks. The host firewall is not changed.
- `allow: ["*"]` is **unrestricted** (the internet and services on the host) and is reported as such; it cannot be
  combined with the lists. `allow: []` is the same as leaving it out. Other `allow` values are refused.
- A small gateway image (Alpine with `socat`) is built on first use.
- The limits apply to containers that run the repo's commands, not to the host-side `docker build` of `image`.

## Container backend limits


- `limits.disk` needs a storage driver with quotas (overlay2 on XFS with pquota). Elsewhere it is **not enforced**;
  a warning is printed and `Instance.unenforced` lists it.
- The `vm` backend is not implemented.
