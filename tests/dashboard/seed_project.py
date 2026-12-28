"""seed_project.py <dir>: a small project with an epic, task, gate, campaign, identity, dispatch and a waiting item,
plus what makes every action button show."""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

from campaign import store  # noqa: E402


def actions(write, make, root: Path) -> dict:
    """What makes every button show: a merge gate, campaigns to start and resume, stopped items, a waiting worker."""
    build_epic = make("Demo build", "--type", "epic")
    build_gate = make("Merge the demo", "--type", "gate", "--assignee", "owner", "--parent", build_epic,
                      "--description", "PR https://github.com/example/demo/pull/1", labels="initiative:demo,gate:build-to-deploy")
    stuck, asking, later = (make(t, "--type", "epic") for t in ("Demo stuck", "Demo asking", "Demo later"))
    question = make("Demo question task", "--parent", asking)

    def campaign(cid, epics, state):
        write(f"campaigns/{cid}/campaign.yaml", f"id: {cid}\nitems:\n" + "".join(f"- id: {e}\n  epic: {e}\n" for e in epics))
        store.approve(root / "campaigns" / cid, "owner", "2026-01-01T00:00:00Z")
        write(f"campaigns/{cid}/state.json", json.dumps(state))

    campaign("c-demo-2", [stuck, asking], {"status": "waiting", "items": {
        stuck: {"status": "parked", "kind": "other", "reason": "the build broke", "artifacts": []},
        asking: {"status": "parked", "kind": "question", "reason": "QUESTION: blue or green?",
                 "artifacts": [f"task:{question}"]}}})
    campaign("c-demo-3", [later, build_epic], {"status": "paused", "items": {}})
    write("campaigns/c-demo-3/PAUSE", "paused for the demo\n")
    did = "2025-12-31T000000Z-beef"      # sorts before the other dispatch
    write(f".claude/dispatch-logs/{did}-brave-otter-{question}.result.waiting",
          "OWNER ACTION: worker ran out of budget 3 times; waiting until this file is deleted\n")
    return {"build_gate": build_gate, "stuck": stuck, "asking": asking, "question": question, "waiting": did,
            "approved": "c-demo-2", "paused": "c-demo-3"}


def seed(root: Path, buttons: bool = False) -> dict:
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
    # the command (the sandbox's fake profile) adds them; the read-only tests count on the smaller project
    more = actions(write, make, root) if buttons else {}
    return {**more, "epic": epic, "task": task, "gate": gate, "campaign": "c-demo-1", "identity": "brave-otter", "dispatch": did}


if __name__ == "__main__":
    print(json.dumps(seed(Path(sys.argv[1]), buttons=True)))
