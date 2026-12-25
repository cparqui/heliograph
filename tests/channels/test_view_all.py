"""View answers for every kind of approval, with words that fit it and no beads ids."""
import re

import pytest

from channels.base import Reply
from test_view import msgs, setup

from channels import view

CASES = [
    ("charter", ["gate:charter"], "Gate: charter — s1", "Charter of series s1", "experiment series"),
    ("series-change", ["gate:charter"], "Gate: series change — s1 request-s1", "Raise the pass mark to 0.9", "changes the scorer"),
    ("feature-charter", ["gate:charter"], "Gate: charter — pl-x-9abc", "Feature charter in features/pl-x-9abc/ x", "start building"),
    ("plan", ["gate:plan"], "Gate: plan — Judge", "Plan the judge", "accept the plan"),
    ("plan-to-design", ["gate:plan-to-design"], "Gate: plan to design", "Summary of the idea", "design phase"),
    ("design-to-build", ["gate:design-to-build"], "Gate: design to build", "Two build epics", "start building"),
    ("build", ["gate:build-to-deploy"], "Gate: build-to-deploy — x", "Ship it", "pull request"),
    ("campaign", ["gate:campaign-next"], "Approve campaign c-1", "Two steps", "start this campaign"),
    ("other", ["gate:rollout-window"], "Which window?", "QUESTION: Friday or Monday?", "write your answer"),
    ("other", ["something-odd"], "Odd one", "Full odd description", "write your answer"),
]


@pytest.mark.parametrize("kind,labels,title,body,hint", CASES)
def test_view_shows_every_kind(tmp_path, kind, labels, title, body, hint):
    desc = f"## What's being approved\n\n{body} (for pl-x-9abc.1)\n\n## How to respond\n\nbr close it"
    b, out = setup(tmp_path, "x", desc, labels=labels)
    b.br.issues["g1"]["title"] = title
    assert view.gate_kind(b.br.issues["g1"]) == kind
    b.handle(Reply("text", "/view g1", "42"))
    t = "\n".join(m["text"] for m in msgs(out))
    assert body.split(" (")[0].replace(" pl-x-9abc/", "") [:12] in t and hint in t
    assert not re.search(r"(?<![\w/.-])pl-x-9abc", t) and "br close" not in t and "error" not in t


def test_long_description_is_not_cropped(tmp_path):
    b, out = setup(tmp_path, "x", "start " + "word " * 2000 + "THE-END", labels=["gate:odd"])
    b.handle(Reply("text", "/view g1", "42"))
    assert msgs(out)[-1]["text"].count("word") == 2000 and "THE-END" in msgs(out)[-1]["text"]


def test_series_change_attaches_the_series_files(tmp_path):
    d = tmp_path / "lab" / "series" / "s1"
    (d / "protected").mkdir(parents=True)
    (d / "goals.yaml").write_text("GOALS")
    (d / "protected" / "gold.jsonl").write_text("SECRET")
    g = {"id": "g1", "title": "Gate: series change — s1 k", "labels": ["gate:charter"],
         "description": f"Change.\n\nSeries directory: {d}\n"}
    docs, note = view.gate_docs(g, tmp_path, lambda: tmp_path / "lab")
    assert [x.text for x in docs] == ["GOALS"] and not note


def test_approval_restarts_a_campaign_that_stopped_waiting(tmp_path):
    from campaign import store
    b, out = setup(tmp_path, "plan", "x", labels=["gate:plan"])
    cdir = tmp_path / "campaigns" / "c-1"
    store.save_campaign(cdir, {"id": "c-1", "policy": "manual", "budget": {}, "items": []})
    store.save_state(cdir, {"status": "halted", "halted": {"reason": "awaiting human"}, "awaited": [{"gate": "g1"}], "items": {}})
    started = []
    b._launch = started.append
    b.push_gates()
    a = next(a for a in msgs(out)[0]["actions"] if a["label"] == "Approve")
    b.handle(Reply("action", a["id"], "42", msgs(out)[0]["ref"]))
    assert started == ["c-1"]
