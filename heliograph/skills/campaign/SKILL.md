---
name: campaign
description: 'Run a campaign: a frozen, human-approved list of epics (experiment, build, design kinds) executed unattended by per-kind handlers, with a decision log and periodic digest. Trigger phrases: "/campaign", "pull the next campaign", "approve the campaign", "campaign status", "run the campaign".'
---

# Campaign — unattended execution of approved epics

A campaign is a static *subgraph* of the beads graph (see `lib/campaign/USAGE.md`, "Campaign subgraph"). `pull` ranks epics (labelled `initiative:<slug>`,
`kind:<experiment|build|design>`, `track:`, `rphase:`) and freezes the top few into
`campaigns/<id>/campaign.yaml`. Once approved, the driver runs each item through the handler for its
`kind`, writes results back to beads as comments, and logs every decision to `decisions.jsonl` and `log.md`.

```bash
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh pull [--dry-run]
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh approve <id>
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh run <id> [--dry-run]
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh run-epic <epic-id> [--dry-run]   # one epic, no campaign
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh tick          # for cron: idempotent
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh report
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh status [--json]
${CLAUDE_PLUGIN_ROOT}/skills/campaign/campaign.sh pause|resume|stop <id>
```

Config: `<project>/.heliograph/campaign.yaml` (see `lib/campaign/config.py` for keys and defaults).
Continuation policy (`continuation.policy`): `manual`, `gate`, `timeout`, `auto`.

Epic estimates go in a fenced block in the epic description:

````
```campaign
series: e0.0.1-vote
cost: {gpu_h: 6, claude: 0.1}
```
````

`cost.gpu_h` is a sizing estimate for drafting campaigns, never a spending limit: the GPU is local and a series
may use as much as it needs. Do not copy it into a charter as a budget, and do not stop or ask when it is used up.

`run-epic` runs one epic's handler in the foreground (usage gate, PAUSE/STOP files and logs under `campaigns/epic-<id>/`) and comments the result on the epic. It refuses an epic with no `kind:` or any `needs:*` label. Exit 0 done, 2 parked (retryable), 1 failed.

The driver never pushes, merges, or closes a gate. Build epics end at `gate:build-to-deploy`.
