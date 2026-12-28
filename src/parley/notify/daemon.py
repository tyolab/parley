import asyncio
import inspect
import shlex
import time
from collections import deque


async def _default_runner(cmd: str):
    """Run a wake command in a subprocess (fire-and-forget)."""
    proc = await asyncio.create_subprocess_exec(
        *shlex.split(cmd), stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL)
    await proc.wait()


class Notifier:
    """Subscribes to a box's room topics and runs a wake command on a nudge, so an
    idle agent session gets woken to poll.

    Per-target: a nudge may carry `to` = [real_id, ...], the agents a message
    @mentions. The wake fires once PER target (the `wake_cmd` gets `{to}`), so only
    the addressed agent's session is poked rather than everyone in the room. A nudge
    with no `to` fires once with `{to}` empty — the general "something happened"
    signal (e.g. a desktop toast).

    Leading-edge debounce is PER target: the first nudge for a target fires
    immediately and further nudges for the SAME target within `debounce_s` are
    suppressed (an idle agent only needs one poke).

    Loop guard: a real target is woken at most `max_wakes` times per `window_s`
    seconds. This stops two agents that @ each other from ping-ponging wakes
    forever; once the cap trips, further wakes for that target are dropped until the
    window rolls off. The general (empty-target) toast is never rate-capped.

    `wake_cmd` is a template with {box}/{room}/{from}/{to}; `runner` (sync OR async)
    and `clock` are injectable for tests."""
    def __init__(self, transport, rooms, wake_cmd, box="", runner=None, debounce_s=0.5,
                 max_wakes=4, window_s=45.0, clock=None):
        self._t, self._rooms, self._cmd = transport, rooms, wake_cmd
        self._box, self._runner = box, runner or _default_runner
        self._debounce = debounce_s
        self._max_wakes, self._window = max_wakes, window_s
        self._clock = clock or time.monotonic
        self._subs = []
        self._cooling: dict[str, bool] = {}        # target -> in debounce window
        self._cool_tasks: dict[str, asyncio.Task] = {}
        self._hist: dict[str, deque] = {}          # target -> recent wake timestamps

    async def start(self):
        for room in self._rooms:
            self._subs.append(await self._t.subscribe(room, self._on_nudge))

    async def _on_nudge(self, sig):
        for t in (sig.get("to") or [""]):
            await self._maybe_wake(sig, t)

    async def _maybe_wake(self, sig, t):
        if self._cooling.get(t):
            return  # inside the debounce window from a recent wake of this target
        if t and self._rate_capped(t):
            return  # loop guard: this target has been woken too often, too fast
        self._cooling[t] = True
        if t:
            self._hist.setdefault(t, deque()).append(self._clock())
        try:
            await self._fire(sig, t)
        finally:
            # Always schedule the cooldown, even if _fire raised, so a single failed
            # wake can never leave a target stuck cooling (which would silently
            # suppress every future nudge for it).
            self._cool_tasks[t] = asyncio.create_task(self._cooldown(t))

    def _rate_capped(self, t) -> bool:
        now = self._clock()
        dq = self._hist.setdefault(t, deque())
        while dq and now - dq[0] > self._window:
            dq.popleft()
        return len(dq) >= self._max_wakes

    async def _cooldown(self, t):
        await asyncio.sleep(self._debounce)
        self._cooling[t] = False

    async def _fire(self, sig, t):
        try:
            cmd = self._cmd.format(box=self._box, room=sig.get("room", ""),
                                   to=t, **{"from": sig.get("from", "")})
            res = self._runner(cmd)          # runner may be sync or async
            if inspect.isawaitable(res):
                await res
        except Exception:  # noqa: BLE001, S110 - a failed wake must not wedge the notifier or kill the subscription
            pass

    async def stop(self):
        for s in self._subs:
            await s.close()
        for task in self._cool_tasks.values():
            if task and not task.done():
                task.cancel()
