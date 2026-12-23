"""Run one tool call in its own process, so the memory it takes goes back when it ends.

HiGHS can grow by about a gigabyte a minute in branch and bound (issue #20). In the server
process that memory would stay after the solve, since freed heap is not reliably returned to
the OS, and an out-of-memory kill would take every other request with it. A child process
returns every byte when it exits, and when the pod's memory limit is reached the kernel kills
the child first (it marks itself as the preferred victim), so the server answers with an
error instead of dying.
"""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
import traceback

# Children fork from a server process that has already imported the package, so a call
# starts in about 10 ms instead of the 0.6 s a fresh interpreter takes to import it.
_ctx = mp.get_context("forkserver")
_ctx.set_forkserver_preload(["glen_opt.server"])
# A hard stop for the whole call: data loading, every solve and the reply. Solves stop
# themselves at their time_limit, so this only ends a call that has gone wrong.
DEADLINE = float(os.environ.get("CALL_DEADLINE", 900))

OUT_OF_MEMORY = {
    "ok": False, "status": "out_of_memory",
    "errors": [{"where": "server", "message": "The call ran out of memory and was stopped."}],
    "next": "Try a smaller model, fewer areas or a shorter time_limit.",
}
TIMED_OUT = {
    "ok": False, "status": "timed_out",
    "errors": [{"where": "server", "message": f"The call did not finish within {DEADLINE:.0f} s and was stopped."}],
    "next": "Try a shorter time_limit or a smaller model.",
}


def _child(conn, fn, args):
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass
    try:
        conn.send(("ok", fn(*args)))
    except BaseException as e:  # noqa: BLE001 -- reported to the parent
        try:
            conn.send(("error", e))
        except Exception:  # unpicklable exception
            conn.send(("error", RuntimeError(traceback.format_exc(limit=5))))
    finally:
        conn.close()


async def run(fn, *args, deadline: float | None = None):
    """fn(*args) in a new process. fn must be importable by name, and its args and result picklable."""
    recv, send = _ctx.Pipe(duplex=False)
    p = _ctx.Process(target=_child, args=(send, fn, args), daemon=True)
    p.start()
    send.close()

    def wait():
        try:
            return recv.recv()
        except EOFError:
            return None

    try:
        msg = await asyncio.wait_for(asyncio.to_thread(wait), deadline or DEADLINE)
    except asyncio.TimeoutError:
        msg = "timeout"
    finally:
        if p.is_alive():
            p.kill()
        await asyncio.to_thread(p.join)
        recv.close()
    if msg == "timeout":
        return dict(TIMED_OUT)
    if msg is None:
        if p.exitcode == -9:
            return dict(OUT_OF_MEMORY)
        raise RuntimeError(f"the solver process ended without a result (exit code {p.exitcode})")
    kind, value = msg
    if kind == "error":
        raise value
    return value
