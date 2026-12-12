"""P7 fix round (eeg-review F1): ``_complete_worker_call`` under anyio's level cancellation.

The connect's bring-up helper (``eeg.board._complete_worker_call``) waits for its
worker thread even when the awaiting coroutine is cancelled.  Starlette and the
TestClient run request handlers inside anyio cancel scopes, and an anyio scope
cancels LEVEL-wise: it re-delivers ``task.cancel()`` on every loop cycle while
the task waits.  The first P7 helper then re-awaited its worker once per cycle
(the loop thread spun at full CPU for the whole bring-up) and finally raised a
fresh ``CancelledError`` that the scope did not recognise as its own, so the
cancellation escaped the scope.

Required: under a cancelled anyio scope the helper still waits for the worker,
awaits a bounded number of times, and the scope catches its own cancellation
(``cancelled_caught``).  Native (edge) cancellation keeps its behaviour: wait
for the worker, then raise the caught ``CancelledError``.
"""

from __future__ import annotations

import asyncio
import threading
import time

import anyio
import pytest

from eeg.board import _complete_worker_call

pytestmark = pytest.mark.tier1

WORKER_S = 0.5
MAX_SHIELD_AWAITS = 3
MAX_LOOP_CPU_S = 0.25


@pytest.fixture()
def shield_awaits(monkeypatch):
    count = {"n": 0}
    real = asyncio.shield

    def counting(awaitable):
        count["n"] += 1
        return real(awaitable)

    monkeypatch.setattr(asyncio, "shield", counting)
    return count


def _slow_worker(done: threading.Event, result="committed", error: Exception | None = None):
    def work():
        time.sleep(WORKER_S)
        done.set()
        if error is not None:
            raise error
        return result

    return work


async def test_level_cancellation_waits_for_the_worker_without_spinning(shield_awaits):
    done = threading.Event()
    escaped = False
    cpu0 = time.process_time()
    try:
        with anyio.CancelScope() as scope:
            asyncio.get_running_loop().call_later(0.05, scope.cancel)
            await _complete_worker_call(_slow_worker(done))
            pytest.fail("the cancelled helper returned normally inside a cancelled scope")
    except asyncio.CancelledError:
        escaped = True
    cpu = time.process_time() - cpu0
    assert done.is_set(), "the helper detached from its worker"
    assert not escaped, "the CancelledError escaped the anyio cancel scope"
    assert scope.cancelled_caught is True
    assert shield_awaits["n"] <= MAX_SHIELD_AWAITS, shield_awaits
    assert cpu < MAX_LOOP_CPU_S, f"the loop thread spun: {cpu:.3f} s CPU over a {WORKER_S} s worker"


async def test_level_cancellation_still_raises_the_workers_own_error(shield_awaits):
    done = threading.Event()
    with pytest.raises(RuntimeError, match="bring-up failed"):
        with anyio.CancelScope() as scope:
            asyncio.get_running_loop().call_later(0.05, scope.cancel)
            await _complete_worker_call(_slow_worker(done, error=RuntimeError("bring-up failed")))
    assert done.is_set()
    assert shield_awaits["n"] <= MAX_SHIELD_AWAITS, shield_awaits


async def test_native_cancellation_waits_then_raises_the_caught_cancel(shield_awaits):
    done = threading.Event()
    task = asyncio.ensure_future(_complete_worker_call(_slow_worker(done)))
    await asyncio.sleep(0.05)
    task.cancel("first request")
    await asyncio.sleep(0.05)
    assert not task.done()
    task.cancel("second request")
    await asyncio.sleep(0.05)
    assert not task.done(), "a second native cancel detached the helper from its worker"
    with pytest.raises(asyncio.CancelledError) as raised:
        await task
    assert done.is_set()
    assert raised.value.args in {("first request",), ("second request",)}, raised.value.args
    assert shield_awaits["n"] <= MAX_SHIELD_AWAITS, shield_awaits


async def test_uncancelled_call_returns_the_workers_result():
    done = threading.Event()
    assert await _complete_worker_call(_slow_worker(done, result="streaming")) == "streaming"
    assert done.is_set()
