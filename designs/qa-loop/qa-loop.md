# Feature QA loop

Status: proposed. Nothing described here is implemented.

## Summary

Today a build epic runs engineer -> integrator -> `gate:build-to-deploy` once. The owner then tries the result, finds
bugs, and files more tasks. This design adds a **feature** workflow that builds, deploys to a sandbox, tests the
running system like an experiment series, and feeds bugs back to the engineer until the goal is met.

Two human gates, nothing in between:

| Gate | When | What the owner approves |
|---|---|---|
| `gate:charter` | before any building | goal, acceptance cases, limits, sandbox profiles, stop rules, budget |
| `gate:build-to-deploy` | after QA passes | merging the feature branch into `main` |

```
charter ──[gate:charter]──> plan ──> ┌─> build ─> integrate ─> QA ─┐ ──> final integrate ──[gate]──> main
                                     └──────── findings <─────────┘
```

Feature epics do not use `gate:plan`: the plan runs unattended, inside the charter's budget and off-limits rules.
Other epic kinds keep their current gates.

## Terms

- **Feature**: an epic with `kind:feature`, driven by a new campaign handler.
- **Round**: one pass of build -> integrate -> QA.
- **Sandbox**: an isolated environment in which the built system is deployed and used.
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
  web: {sandbox: browser}
acceptance:                # each must pass; some may live only in protected/
  - id: A1
    behaviour: Uploading a CSV produces one record per row.
    check: protected/cases/a1.sh
metrics:
  - name: import_seconds
    by: [rows]             # measured per input class
    values: [10, 1000, 100000]
    max: {"100000": 60}    # optional; without a limit the metric is only reported
off_limits: []             # paths, APIs, behaviours that must not change
decisions: []              # choices already made, so agents do not ask again
stop:
  max_rounds: 6
  plateau_rounds: 2        # rounds without fewer open serious findings
  quiet_rounds: 1          # exploration rounds with no new serious finding
usage: {}                  # same keys as experiment goals.yaml
```

Approval records a hash of `charter.yaml`, `protected/` and each repo's sandbox config. The handler refuses to
continue if any of them changes. Changing the charter means a new `gate:charter`.

Hashing detects edits, not reads. Hidden cases are only hidden once engineer workers can no longer read the meta repo
(see [Worker isolation](#worker-isolation)).

## Plan and build

The architect splits the feature into build work. Each round is a child build epic per repo, with one engineer task
and one integrator task, so the existing build handler runs it.

The engineer writes unit tests and, where useful, integration tests. The integrator reviews, runs them, and merges the
run branch into the feature branch. In this mode it must **not** open a PR or file a gate, which its role currently
tells it to do; the dispatch envelope needs to say which mode it is in.

## QA

A new `qa` role. It gets the charter and the running sandbox. It does not get the engineer's notes or task comments,
and it does not fix code.

Each round:

1. **Deploy** the feature branch commits into a fresh sandbox.
2. **Run cases.** The handler, not an agent, runs every acceptance case and every earlier reproduction, and records
   exit codes and timings.
3. **Explore.** The QA agent tries to break the system: empty, malformed and very large inputs, repeated and
   concurrent use, restarts, failing dependencies, upgrade from existing data.
4. **Confirm.** The handler reruns each reported reproduction. It counts only if it fails on the current commits.
   Intermittent failures are reported as such with their failure rate.
5. **Score** into `metrics.json` and a short report, then apply the stop rules.

A finding holds: id, severity, reproduction command, expected and observed behaviour, and the charter line or evident
defect (crash, data loss, hang) that makes it wrong. Something that is merely debatable is a note for the owner, not a
finding. This keeps QA from expanding the scope.

| Severity | Meaning | Blocks success |
|---|---|---|
| blocker | acceptance case fails, crash, data loss, security hole | yes |
| major | wrong result in a realistic use | yes |
| minor | cosmetic or unlikely | no, listed in the handback |

Confirmed reproductions are added to `protected/found/` and rerun in every later round.

### Fix rounds

Open findings become the engineer task of the next round. The engineer gets reproductions for visible cases; for
hidden cases it gets a description of the failing behaviour, not the case. Each fix should add a test.

### Stopping

- **Success:** every acceptance case passes, every metric limit holds, no open blocker or major finding, and
  `quiet_rounds` exploration rounds found nothing new that is serious.
- **Give up:** `max_rounds`, plateau, budget exhausted, or a question the charter cannot answer. The feature is parked
  with the report. No merge gate is filed. The owner can raise limits, re-charter, or drop it.

A sandbox that fails to start for infrastructure reasons is retried as transient and does not count as a round.

### Questions during the loop

Minor choices: the agent picks one, records it in the round report, and continues. A choice that would invalidate the
result parks the feature. Frequent parks of this kind mean the charter step is asking too little.

## Metrics

QA records each metric per input class, as in experiment rounds, and compares with the previous round. Only limits set
in the charter can fail a round. Each result records the sandbox profile and host, since timings from different
environments are not comparable.

## Final integration

After success, one integrator task:

1. merges current `main` into the feature branch;
2. if that changed anything, redeploys and reruns all cases;
3. opens the PR to `main` and files `gate:build-to-deploy` with the QA report, metrics, open minor findings, the
   agent's recorded choices, and any change to sandbox config.

Closing the gate `approved:` merges through the existing devops path. Closing it `revise: <text>` starts another round
with that text as findings, so bugs the owner hits by hand go straight back into the loop.

## Sandbox configuration

Each repo declares named profiles in `.heliograph/sandbox.yaml`, so one repo can have, say, a fast profile for a
library and a full one for its service stack.

```yaml
default: unit
profiles:
  unit:
    backend: container          # container | vm
    image: python:3.12
    network: {allow: []}        # deny by default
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
    secrets: [TEST_API_KEY]     # names only; values come from the host, test credentials only
```

The charter picks a profile per repo.

**Config is read from `main`, never from the feature branch**, so an agent cannot loosen its own sandbox. A change to
it goes through the merge gate and applies to later features.

### Backends

| Backend | Use | Note |
|---|---|---|
| `container` | libraries, CLIs, single processes | never given the host Docker socket |
| `vm` | service stacks | compose files run with their own daemon, so fixed ports and container names do not collide |

Rules for every backend: a fresh instance per round; network denied except what the profile allows; no host
filesystem beyond the checkout and a results directory; no production credentials or data. External services need
fakes, recordings or test accounts. Building these is likely the largest per-repo cost.

## Worker isolation

Workers today run on the host with unrestricted `Bash`; the worktree fence is a prompt instruction. Removing human
checkpoints raises the stakes:

- The "no merge to `main` without a gate" rule must be enforced outside the prompt: branch protection on the remote,
  and no credentials that can merge to `main` in any loop worker.
- Engineer and QA workers should themselves run isolated, with access to their checkout, the sandbox and the model
  API. This is also what makes hidden cases hidden.

## Changes needed

| Area | Change |
|---|---|
| `lib/campaign` | `kind:feature` handler with a round state machine, stop rules, hash checks |
| `lib/sandbox` (new) | profile loading, `container` and `vm` backends, lifecycle commands |
| `lib/experiment` | share the usage gate, state and halt handling rather than copy them |
| `skills/dispatch` | per-epic base ref; feature mode in the envelope; isolated workers |
| `roles` | new `qa.yaml`; feature mode for the integrator |
| `skills/plan`, templates | `kind:feature`, charter template |

## Phases

Each phase is usable on its own.

1. **Loop on a simple repo.** Feature handler, charter and gate, rounds, `container` profile. Try it on heliograph.
2. **Isolated workers** and enforced protection of `main`. Required before unattended use on anything with credentials.
3. **VM backend** and the first service-stack profile with its fakes.
4. **Metrics trends** and a per-repo QA playbook.

Judge it by **bugs the owner still finds after handback**. Each one is added to the repo's QA playbook
(`.heliograph/qa-playbook.md`), which the QA role reads.

## Open questions

1. Where do QA and engineer agents run relative to the system under test, and how do they get model access without
   exposing the host's credentials?
2. Should a parked feature offer the partial result for review, or only the report?
3. Do multi-repo features merge atomically, or one repo at a time in a stated order?
4. Should the owner be able to keep the final sandbox running to try the feature before approving?
5. What share of the budget is reserved for QA, so building cannot use all of it?
