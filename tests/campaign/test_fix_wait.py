"""A handler that is waiting on a fix (Result.wait_s) is looked at again later; other items go on."""
from campaign import store
from campaign.driver import run_campaign
from campaign.types import Result
from test_campaign import beads, cfg, drafted
from test_usage import Clock


def test_waiting_item_does_not_hold_up_the_others(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    seen = []

    def h(epic, ctx):
        seen.append(epic)
        if epic == seen[0] and seen.count(epic) == 1:
            return Result("parked", "a fix is under way", "a fix is under way", retry=True, wait_s=60)
        return Result("done", "ok")

    clock = Clock()
    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h}, now=clock.now, sleep=clock.sleep)
    assert seen[0] == seen[-1] and len(seen) == len(set(seen)) + 1 and len(set(seen)) > 1
    assert {v["status"] for v in st["items"].values()} == {"done"}
