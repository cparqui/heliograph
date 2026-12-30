# Feature QA loop

Status: phase 1 implemented (sandbox `container` backend, charter gate, QA round, round loop, final integration), not yet
tried end to end. There is no architect split: the handler writes each engineer task from the charter and findings.

## Summary

Today a build epic runs engineer -> integrator -> `gate:build-to-deploy` once. The owner then tries the result, finds
bugs, and files more tasks. This design adds a **feature** workflow that builds, deploys to a sandbox, tests the
running system like an experiment series, and feeds bugs back to the engineer until the goal is met.

Two human gates, nothing in between:

| Gate | When | What the owner approves |
|---|---|---|
| `gate:charter` | before any building | goal, design coverage, acceptance cases, limits, sandbox profiles, stop rules, budget |
| `gate:build-to-deploy` | after QA passes | merging the feature branch into `main` |

```
charter ──[gate:charter]──> plan ──> ┌─> build ─> integrate ─> QA ─┐ ──> final integrate ──[gate]──> main
                                     └──────── findings <─────────┘
```

Today the owner decides both. Heliograph v2 proposes that an approver agent may decide `gate:charter` once it has
agreed with the owner often enough; changing an approved charter's protected files, and merging to `main`, stay with
the owner. v2 also proposes running agents in containers, not on the host as described under
[Where things run](#where-things-run). See `designs/heliograph-v2/` in the meta repo.

Feature epics do not use `gate:plan`: the plan runs unattended, inside the charter's budget and off-limits rules.
Other epic kinds keep their current gates.

## Terms

- **Feature**: an epic with `kind:feature`, driven by a new campaign handler.
- **Round**: one pass of build -> integrate -> QA.
- **Sandbox**: a container or VM in which the built system is deployed and used.
- **Probe**: one exploratory command or script that tries to break the system.
- **Case**: one reproducible check against the running system.
- **Finding**: a confirmed failure, with a reproduction.

## Branches

| Branch | Cut from | Merged into | Needs a gate |
|---|---|---|---|
| `feature/<feature-id>` | `main` | `main` | yes |
| `epic/<round-epic-id>` (the run branch) | feature branch | feature branch | no |
| `agent-<name>/task-<id>` | run branch | run branch | no |

The feature branch may hold code that has not passed QA. `main` never does. A feature that spans repos has one feature
branch per repo, and QA deploys the recorded set of commits together.

`dispatch.sh` currently cuts every epic branch from `main`. It needs a per-epic base ref.

## Charter

Drafted by the researcher role, which asks all its questions before the gate. Stored in the meta repo:

```
features/<feature-id>/
  charter.yaml
  protected/     acceptance cases, including hidden ones (hash-checked)
  rounds/NN/     commits, sandbox profile, results, metrics.json, findings, report
  state.json     round, step, usage, halt reason
```

```yaml
goal: >
  What the feature is and what it must do, in the owner's terms.
repos:
  service-a: {sandbox: default}
  web: {sandbox: [real-data, fake-data], real: real-data}  # one profile, or several; `real` has real data
design: [designs/import/import.md]   # optional: documents for the design reviewer
coverage:                  # every in-scope design item
  - {item: "Upload a CSV", case: A1}              # one id or a list
  - {item: "Upload a spreadsheet", case: not in this build}
acceptance:                # each must pass; some may live only in protected/
  - id: A1
    repo: service-a          # required when there is more than one repo
    behaviour: Uploading a CSV produces one record per row.
    check: protected/cases/a1.sh
metrics:
  - name: import_seconds
    by: [rows]             # measured per input class
    values: [10, 1000, 100000]
    max: {"100000": 60}    # optional; without a limit the metric is only reported
    measured_on: real      # optional: the limit holds for the real-data profile
off_limits: []             # paths, APIs, behaviours that must not change
decisions: []              # choices already made, so agents do not ask again
stop:
  max_rounds: 10           # default 10
  plateau_rounds: 2        # rounds without fewer open serious findings
  quiet_rounds: 1          # exploration rounds with no new serious finding
  minor_rounds: 2          # optional: fix rounds for minor findings alone (default 2)
explore:
  max_probes: 40           # per round
  patience: 15             # end exploration after this many probes in a row with nothing new
usage: {}                  # same keys as experiment goals.yaml
```

### Coverage

A loop meets exactly what its charter tests, so the charter lists what the design asks for. Every in-scope design item
maps to acceptance ids or is marked `not in this build`. `gate:charter` shows the table; the owner checks that nothing
is missing from it, which the handler cannot. A new charter without a table is refused. One approved before the table
existed keeps running, without a design review. The engineer is given the items in scope. The `design` documents are
not hashed: the approved contract is the table.

A case names its `profile` when its repo has more than one. Every profile is covered by the sandbox config hash.

Approval records a hash of `charter.yaml`, `protected/` and each repo's sandbox config. `protected/found/` is
excluded, because QA adds to it; `state.json` records the hash of each file there instead. The handler refuses to
continue if any of them changes. Changing the charter means a new `gate:charter`.

Hashing detects edits, not reads. Hidden cases are withheld from the engineer's instructions, but workers run on the
host and could read them (see [Where things run](#where-things-run)).

## Plan and build

The architect splits the feature into build work. Each round is a child build epic per repo, with one engineer task
and one integrator task, so the existing build handler runs it.

The engineer writes unit tests and, where useful, integration tests. The integrator reviews, runs them, and merges the
run branch into the feature branch. In this mode it must **not** open a PR or file a gate, which its role currently
tells it to do; the dispatch envelope needs to say which mode it is in.

## QA

A new `qa` role, running in Claude Code on the host and working in the sandbox over SSH. It gets the charter and
access to the running sandbox. It is not given the engineer's notes or task comments, and it does not fix code.

Each round:

1. **Deploy** the feature branch commits into a fresh sandbox.
2. **Run cases.** The handler, not an agent, runs every acceptance case and every earlier reproduction, and records
   exit codes and timings.
3. **Explore.** The QA agent tries to break the system: empty, malformed and very large inputs, repeated and
   concurrent use, restarts, failing dependencies, upgrade from existing data. It runs at most `max_probes` probes,
   and stops early after `patience` probes in a row find nothing new.
   **Usability.** Where there is a UI, the QA agent also judges screenshots, navigation and readability, on the
   `real` profile of each repo that declares one. These are judgements, so they need a screenshot from the round
   instead of a reproduction. A `major` one blocks success, a `minor` one gets the minor fix rounds; neither is
   carried over, so it is closed by the next round not reporting it.
4. **Design review.** Only in a round where every acceptance case passes, and before exploring: a separate agent, on
   its own fresh sandboxes, marks every in-scope item `met`, `partial` or `missing`. Each `partial` or `missing` item
   becomes a `major` finding (`design-<n>`) for the fix rounds. An unmarked item means the round could not run. The
   first review restarts the plateau count, since it can add findings the cases never showed.
5. **Confirm.** The handler reruns each reported reproduction. It counts only if it fails on the current commits.
   Intermittent failures are reported as such with their failure rate.
6. **Score** into `metrics.json` and a short report, then apply the stop rules.
7. **Tear down** the sandbox. This also happens when a round fails or is interrupted.

A finding holds: id, severity, reproduction command, expected and observed behaviour, and the charter line or evident
defect (crash, data loss, hang) that makes it wrong. Something that is merely debatable is a note for the owner, not a
finding. This keeps QA from expanding the scope.

| Severity | Meaning | Blocks success |
|---|---|---|
| blocker | acceptance case fails, crash, data loss, security hole | yes |
| major | wrong result in a realistic use | yes |
| minor | cosmetic or unlikely | no, but fixed too (see [Fix rounds](#fix-rounds)) |

Confirmed reproductions are added to `protected/found/` and rerun in every later round.

**Each bug is recorded once.** The QA agent is given the recorded findings (and the ids of failing acceptance cases)
and told not to report them again, or to name one with `same_as`. The handler treats a confirmed report as an existing
record of the same repo when `same_as`, the id without its `rNN-` prefix, or the script matches: nothing new is filed,
and a higher severity is taken over. If the recorded reproduction passed this round, it is first rerun 3 times; only if
it passes every time is the report filed, since the old check does not catch it. The open list holds one entry per bug,
also for duplicates recorded by earlier versions. A bug reported under a different id and script, without `same_as`,
is not recognised.

### Running a round by hand

```
PYTHONPATH=heliograph/lib python3 -m campaign.qa round <feature-id> [--meta DIR] [--ref REF]
```

It needs an approved charter and deploys `feature/<feature-id>` unless `--ref` is given. Results go to
`features/<id>/rounds/NN/`. Exit code 0 means passed, 1 not passed, 2 the round could not run and does not count.
Stop rules belong to the loop and are not applied by one round.

- A case is run from `/work` with the profile's environment. `.py` runs with `python3`, `.sh` with `sh`, and a file
  with a `#!` line runs itself. Exit 0 passes. A case prints `METRIC <name> <input> <number>` to record a metric.
- The QA agent probes through `campaign.qa probe`, which counts probes and refuses them past `max_probes` or
  `patience`. The agent could call SSH directly, so this is a guard, not enforcement.
- Each reproduction is confirmed by running it 3 times on a fresh sandbox.

### Web applications

A profile with `image: heliograph/browser` gets headless Playwright and Chromium (plus pinned PyYAML, FastAPI, uvicorn, Jinja2
and httpx, so these work with the network off) inside the sandbox, next to the app.
A case or reproduction can be a Python browser script using `from hg_browser import page`, which saves a screenshot,
console errors, page errors and failed requests to `/results`. For server logs, either write them under `/results`
or give the profile a `logs` command, whose output is saved in the round directory.

### Fix rounds

Open findings become the engineer task of the next round. The engineer gets reproductions for visible cases; for
hidden cases it gets a description of the failing behaviour, not the case. A case is hidden
when its check is under `protected/hidden/`; for any other acceptance case the engineer gets the check's path and the
last 2000 characters of its output. Each fix should add a test.

Confirmed minor findings go into the fix round together with the serious ones. The engineer may defer one only when it
is both minor in effect and large in effort, by commenting `DEFER <finding-id> <hours>h: <reason>` on the engineer
task. The handler accepts it only for a minor finding of that round, with a reason and an estimate of at least 1 h;
blocker and major findings (including failed metric limits) cannot be deferred. A deferred finding is not sent again,
and is listed with its estimate and reason at the merge gate. If it is later rated blocker or major, it is fixed.

Once no serious finding is open, minor findings alone get at most `minor_rounds` (default 2) further fix rounds per
feature; the count restarts only on `revise:`. These rounds do not count towards `max_rounds`. After them the loop goes
to the merge gate with what is left.

### Stopping

- **Success:** every acceptance case passes, every metric limit holds, no open blocker or major finding, and
  `quiet_rounds` exploration rounds found nothing new that is serious. Minor findings do not affect whether a round
  passes; they only delay the gate while a minor fix round is still allowed.
- **Plateau** counts open serious findings only. A round with none resets the count, so minor findings never cause it.
- **Give up:** `max_rounds`, plateau, budget exhausted, or a question the charter cannot answer. The feature is parked
  with the report. No PR is opened and no merge gate is filed. The report gives the command to view the changes in
  each repo (`git diff main...feature/<feature-id>`). The owner can raise limits, re-charter, or drop it.

A sandbox that fails to start for infrastructure reasons is retried as transient and does not count as a round.

### Questions during the loop

Minor choices: the agent picks one, records it in the round report, and continues. A choice that would invalidate the
result parks the feature. Frequent parks of this kind mean the charter step is asking too little.

## Budget

One budget covers the whole workflow (`usage` in the charter); nothing is reserved per stage. Exploration is the
open-ended part, so it is bounded by probe count instead.

The defaults of 40 probes and patience 15 are starting guesses, not measurements. Each round records the probe number
at which every finding appeared and the cost of exploration, so the defaults can be tuned after a few features. A QA
worker also needs a per-run cost cap large enough for its probe limit.

## Metrics

QA records each metric per input class, as in experiment rounds, and compares with the previous round. Only limits set
in the charter can fail a round. Each result records the sandbox profile and host, since timings from different
environments are not comparable.

## Final integration

After success, one integrator task:

1. merges current `main` into the feature branch;
2. if that changed anything, redeploys and reruns all cases;
3. opens one PR to `main` per repo and files a single `gate:build-to-deploy` for the feature, with the coverage table and
   each item's status, the PRs and their merge order, the QA report, metrics, open and deferred minor findings, the agents' recorded choices, any change to sandbox
   config, and the command to start the sandbox.

Closing the gate `approved:` merges the PRs in the stated order through the existing devops path. The merges are not
atomic: if one fails, the rest stop and the owner is told. Closing it `revise: <text>` starts another round
with that text as findings, so bugs the owner hits by hand go straight back into the loop.

## Trying the result

The owner can start a feature's final build with one command and remove it with another:

```
sandbox up <feature-id>      # deploys the recorded commits, prints how to reach them
sandbox down <feature-id>
```

Agents never leave a sandbox running. One the owner starts stays up until the owner removes it.

## Sandbox configuration

Each repo declares named profiles in `.heliograph/sandbox.yaml`, so one repo can have, say, a fast profile for a
library and a full one for its service stack.

```yaml
default: unit
profiles:
  unit:
    backend: container          # container | vm
    image: python:3.12
    network: {}                 # deny by default
    limits: {cpus: 4, memory: 8G, disk: 20G, minutes: 30}
    build: ["uv", "sync"]
    test: ["uv", "run", "pytest"]
  stack:
    extends: unit
    backend: vm                 # has its own Docker daemon
    limits: {cpus: 8, memory: 16G, disk: 80G, minutes: 90}
    up: ["docker", "compose", "up", "-d"]
    ready: ["./scripts/healthcheck.sh"]
    seed: ["./scripts/seed.sh"]
    down: ["docker", "compose", "down", "-v"]
    env: {PAYMENTS_URL: "http://fake-payments:8080"}
    env_files: [".env.sandbox"] # local files on the host, mounted into the sandbox; never committed
    logs: ["docker", "compose", "logs", "--no-color"]
    ports: [8000, "9001:9000"]  # PORT or HOST:SANDBOX, published on 127.0.0.1 only
    data:                       # host data to bring in
      - {from: "~/datasets/app", to: data, mode: copy}     # to: relative to /work, or absolute
      - {from: "/srv/reference", to: /mnt/ref, mode: ro}
```

The charter picks one or more profiles per repo, for example real data with the app in dry-run mode, and fake data
read-write. Dry-run belongs to the app under test (the profile turns it on by env or command); heliograph does not
implement it.

**Network** is default deny. `network.hosts` (`name:port`, forwarded by a gateway container; `host.local` is this
machine) apply except during `build`, `network.build_hosts` only during it, and `network.docker` joins existing
Docker networks, exposing every port on them. Details and limits: `heliograph/lib/sandbox/README.md`.

**Ports** are published only by `sandbox up`, so the owner can open the app on the host. They are forwarded over the
same `docker exec` SSH channel, so the network rules stay in force.

**Data** and `env_files` can never be written back to the host. `copy` (the default) streams a private copy into the
sandbox; `ro` is read-only there. A source holding secrets or channel config (`.env*`, `channels.yaml`, `gh`, `.ssh`, `.claude`, git or
netrc credentials, Telegram config) is refused, as is one holding the home directory. The check goes by file name, so
it does not find a secret stored under another name. Only `env_files` brings secrets in.

- `data` and `env_files` sources are read on the host as you and streamed in, so mode 600 files that container root
  cannot read (NFS root squash) work. Host permissions are never changed; ownership, ACLs and xattrs are not carried
  over, so files are owned by root inside. `ro` data and `env_files` are read-only in the sandbox (a bind mount if
  everything is world-readable, otherwise a per-instance Docker volume removed with the sandbox; a volume is a
  snapshot, so later host changes do not show).
- `data` may name `.claude/agents`, `.claude/roles` and `.claude/dispatch-logs` (or paths under them). `.claude`
  itself, anything else under it and every other secret name are refused, also through symlinks or when nested inside
  a listed directory.

**Config is read from `main`, never from the feature branch**, so an agent cannot loosen its own sandbox. A change to
it goes through the merge gate and applies to later features.

### Backends

| Backend | Use | Note |
|---|---|---|
| `container` | libraries, CLIs, single processes | Docker on the host; never given the host Docker socket |
| `vm` | service stacks | local VM with its own Docker daemon, so fixed ports and container names do not collide |

The backend is an interface (create, wait for SSH, copy in, run, destroy), so cloud backends can be added later.

Rules for every backend: a fresh instance per round, reachable over SSH with a key made for that instance; network
denied except what the profile allows; no host filesystem beyond the checkout, the listed `env_files` and `data`, and
a results directory. External services need fakes, recordings or test accounts. Building these is likely the largest per-repo
cost.

## Where things run

| What | Where |
|---|---|
| Campaign handler, engineer, integrator and QA agents | Claude Code on the owner's host |
| The system under test | a container or VM, which agents reach over SSH |

The sandbox contains the system under test, not the agents. Model access and the host's credentials never need to
enter it.

Secrets the system needs come from local `.env` files listed in the profile. Whatever those files hold is usable by
the code under test and by QA probes, so they should carry test credentials.

Known limits of running agents on the host with unrestricted `Bash`:

- "Use the sandbox", "do not read hidden cases" and "do not merge without a gate" are instructions, not enforcement.
- Branch protection on the remote is recommended, so that merging to `main` does not depend on an instruction alone.

## Changes needed

| Area | Change |
|---|---|
| `lib/campaign` | `kind:feature` handler with a round state machine, stop rules, hash checks |
| `lib/sandbox` (new) | profile loading, `container` and `vm` backends, SSH access, `up`/`down` commands |
| `lib/experiment` | share the usage gate, state and halt handling rather than copy them |
| `skills/dispatch` | per-epic base ref; feature mode and sandbox access in the envelope |
| `roles` | new `qa.yaml`; feature mode for the integrator |
| `skills/plan`, templates | `kind:feature`, charter template |

## Phases

Each phase is usable on its own.

1. **Loop on a simple repo.** Feature handler, charter and gate, rounds, `container` profile with SSH,
   `sandbox up`/`down`. Try it on heliograph.
2. **VM backend** and the first service-stack profile with its fakes and `.env` files.
3. **Metrics trends** and a per-repo QA playbook.

Judge it by **bugs the owner still finds after handback**. Each one is added to the repo's QA playbook
(`.heliograph/qa-playbook.md`), which the QA role reads.
