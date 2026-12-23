import os
import signal
import time

import pytest

from glen_opt import isolate

pytestmark = pytest.mark.anyio


def add(a, b):
    return {"sum": a + b, "pid": os.getpid()}


def fail():
    raise ValueError("bad spec")


def killed():
    # What the kernel's OOM killer does to the child.
    os.kill(os.getpid(), signal.SIGKILL)


def slow():
    time.sleep(30)


def oom_score():
    with open("/proc/self/oom_score_adj") as f:
        return int(f.read())


async def test_runs_in_another_process():
    out = await isolate.run(add, 2, 3)
    assert out["sum"] == 5 and out["pid"] != os.getpid()


async def test_error_is_raised_in_parent():
    with pytest.raises(ValueError, match="bad spec"):
        await isolate.run(fail)


async def test_killed_child_reports_out_of_memory():
    out = await isolate.run(killed)
    assert out["status"] == "out_of_memory" and not out["ok"]


async def test_deadline_stops_the_child():
    t = time.monotonic()
    out = await isolate.run(slow, deadline=1)
    assert out["status"] == "timed_out" and time.monotonic() - t < 10


async def test_child_is_first_oom_victim():
    assert await isolate.run(oom_score) == 1000
