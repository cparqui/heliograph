"""seed_project.py <dir>: a small project with an epic, task, gate, campaign, identity, dispatch and a waiting item."""
import json
import subprocess
import sys
from pathlib import Path


def seed(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)

    def run(*a):
        return subprocess.run(a, cwd=root, check=True, capture_output=True, text=True).stdout

    def make(title, *a, labels="initiative:demo"):
        return json.loads(run("br", "create", title, "--labels", labels, "--json", *a))["id"]

    def write(rel, text):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)

    run("git", "init", "-q")
    run("br", "init", "--prefix", "pl")
    epic = make("Demo <epic>", "--type", "epic")
    task = make("Demo task", "--parent", epic)
    gate = make("Approve the demo", "--type", "gate", "--assignee", "owner", "--parent", epic,
                labels="initiative:demo,gate:plan")
    write(".heliograph/campaign.yaml", "continuation:\n  gate_assignee: owner\n")
    write("campaigns/c-demo-1/campaign.yaml", f"id: c-demo-1\nitems:\n- id: {epic}\n  epic: {epic}\n")
    write(".claude/agents/brave-otter/identity.md", "# brave-otter\n")
    did = "2026-01-01T000000Z-abcd"
    write(f".claude/dispatch-logs/{did}-brave-otter-{task}.meta.json",
          # same keys as the .meta.json that skills/dispatch/dispatch.sh writes
          json.dumps({"dispatch_id": did, "worker": "brave-otter", "role": "engineer", "task_id": task, "epic_id": epic,
                      "action": "start", "log": str(root / f".claude/dispatch-logs/{did}-brave-otter-{task}.log"),
                      "bank": "brave-otter::demo", "worktree": str(root), "branch": f"agent-brave-otter/task-{task}"}))
    return {"epic": epic, "task": task, "gate": gate, "campaign": "c-demo-1", "identity": "brave-otter", "dispatch": did}


if __name__ == "__main__":
    print(json.dumps(seed(Path(sys.argv[1]))))
