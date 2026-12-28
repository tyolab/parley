import asyncio

import pytest

from parley.notify.daemon import Notifier
from parley.transports.fake import FakeTransport


@pytest.mark.asyncio
async def test_wake_fires_once_per_mention_target_with_to_filled():
    transport = FakeTransport()
    calls = []
    async def runner(cmd): calls.append(cmd)
    n = Notifier(transport, rooms=["r"], wake_cmd="wake {to}", runner=runner, debounce_s=0)
    await n.start()
    await transport.publish("r", {"room": "r", "from": "a", "to": ["b-agent-x", "b-agent-y"]})
    await asyncio.sleep(0.05)
    await n.stop()
    assert sorted(calls) == ["wake b-agent-x", "wake b-agent-y"]


@pytest.mark.asyncio
async def test_no_mention_fires_one_general_wake_with_empty_to():
    transport = FakeTransport()
    calls = []
    async def runner(cmd): calls.append(cmd)
    n = Notifier(transport, rooms=["r"], wake_cmd="toast {from} {to}", runner=runner, debounce_s=0)
    await n.start()
    await transport.publish("r", {"room": "r", "from": "a", "to": []})
    await asyncio.sleep(0.05)
    await n.stop()
    assert calls == ["toast a "]  # {to} empty -> general activity toast


@pytest.mark.asyncio
async def test_debounce_is_per_target_not_global():
    # two DIFFERENT targets within the debounce window both fire; a repeat of the
    # same target is suppressed.
    transport = FakeTransport()
    calls = []
    async def runner(cmd): calls.append(cmd)
    n = Notifier(transport, rooms=["r"], wake_cmd="{to}", runner=runner, debounce_s=10)
    await n.start()
    await transport.publish("r", {"room": "r", "from": "a", "to": ["x"]})
    await transport.publish("r", {"room": "r", "from": "a", "to": ["y"]})  # different target: fires
    await transport.publish("r", {"room": "r", "from": "a", "to": ["x"]})  # same target: debounced
    await asyncio.sleep(0.05)
    await n.stop()
    assert sorted(calls) == ["x", "y"]


@pytest.mark.asyncio
async def test_loop_guard_caps_wakes_per_target():
    # A target can be woken at most max_wakes times in the window, so two agents that
    # @ each other cannot ping-pong wakes forever. debounce_s=0 so only the cap bites.
    transport = FakeTransport()
    calls = []
    async def runner(cmd): calls.append(cmd)
    clock = {"t": 0.0}
    n = Notifier(transport, rooms=["r"], wake_cmd="{to}", runner=runner,
                 debounce_s=0, max_wakes=3, window_s=100, clock=lambda: clock["t"])
    await n.start()
    for _ in range(6):
        clock["t"] += 1  # advance inside the window, past the per-target debounce
        await transport.publish("r", {"room": "r", "from": "a", "to": ["b"]})
        await asyncio.sleep(0.01)
    await n.stop()
    assert calls == ["b", "b", "b"]  # 6 attempts, capped at 3


@pytest.mark.asyncio
async def test_loop_guard_window_rolls_off():
    transport = FakeTransport()
    calls = []
    async def runner(cmd): calls.append(cmd)
    clock = {"t": 0.0}
    n = Notifier(transport, rooms=["r"], wake_cmd="{to}", runner=runner,
                 debounce_s=0, max_wakes=1, window_s=10, clock=lambda: clock["t"])
    await n.start()
    await transport.publish("r", {"room": "r", "from": "a", "to": ["b"]})
    await asyncio.sleep(0.01)
    clock["t"] = 5    # still inside window -> capped
    await transport.publish("r", {"room": "r", "from": "a", "to": ["b"]})
    await asyncio.sleep(0.01)
    clock["t"] = 20   # window rolled off -> fires again
    await transport.publish("r", {"room": "r", "from": "a", "to": ["b"]})
    await asyncio.sleep(0.01)
    await n.stop()
    assert calls == ["b", "b"]


@pytest.mark.asyncio
async def test_general_toast_is_never_rate_capped():
    transport = FakeTransport()
    calls = []
    async def runner(cmd): calls.append(cmd)
    n = Notifier(transport, rooms=["r"], wake_cmd="t", runner=runner,
                 debounce_s=0, max_wakes=1, window_s=100)
    await n.start()
    for _ in range(4):
        await transport.publish("r", {"room": "r", "from": "a", "to": []})
        await asyncio.sleep(0.01)
    await n.stop()
    assert calls == ["t", "t", "t", "t"]  # empty-target toasts bypass the loop guard
