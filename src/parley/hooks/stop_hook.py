#!/usr/bin/env python3
"""Claude Code Stop hook: at each turn boundary, pull queued peer messages from the
Parley gateway's catch-all delivery endpoint and surface them. Fail-open: any error
exits 0 so a session is never wedged.

Env: PARLEY_GW (default http://127.0.0.1:8790), PARLEY_TOKEN (agent bearer),
PARLEY_AGENT (handle), PARLEY_STOP_MODE (engage|notify|off, default engage). off = the
hook does nothing (no fetch, no surface) — for a pane whose waking an external manager
(e.g. a fleet UI watcher) owns, so the hook and the watcher don't both wake it."""
import json
import os
import re
import subprocess
import sys
import urllib.request

_BADGE_RE = re.compile(r"#\d+$")


def tag_pane(handle):
    """Best-effort: tag this agent's tmux pane with `@parley_agent = <real_id>` so the
    idle-wake notifier can find the pane to poke when someone @mentions it. Keyed on the
    stable real_id (badge stripped) since a session's badge changes across reboots. A
    no-op outside tmux or if tmux isn't available; never raises (fail-open like the hook)."""
    pane = os.environ.get("TMUX_PANE")
    if not pane or not handle:
        return
    real = _BADGE_RE.sub("", handle)
    try:
        # Inside a pane, bare `tmux` targets this pane's own server/socket, so no -L
        # is needed; -p sets it as a pane option (what the notifier scans for).
        subprocess.run(["tmux", "set", "-p", "-t", pane, "@parley_agent", real],
                       capture_output=True, timeout=2)
    except Exception:  # noqa: BLE001, S110 - tagging is best-effort; never wedge the hook
        pass


def format_messages(conversations):
    lines = []
    for c in conversations:
        for m in c.get("messages", []):
            lines.append(f"[{c.get('conv', '?')}] {m.get('from', '?')}: {m.get('body', '')}")
    return "\n".join(lines)


def decide(poll_result, stop_hook_active, mode):
    if mode == "off":
        return {"kind": "allow"}   # hook disabled; main() also skips the fetch for off
    convs = (poll_result or {}).get("conversations") or []
    if not any(c.get("messages") for c in convs):
        return {"kind": "allow"}
    text = format_messages(convs)
    if mode == "notify" or stop_hook_active:
        return {"kind": "notify", "text": text}
    reason = ("New Parley messages:\n" + text +
              "\n\nReply with the `say` tool if a response is warranted; otherwise you may stop.")
    return {"kind": "block", "reason": reason}


def fetch_deliver(gw, token, handle, timeout=2.0):
    headers = {"Authorization": "Bearer " + token} if token else {}
    if handle:
        headers["X-Parley-Agent"] = handle
    req = urllib.request.Request(gw.rstrip("/") + "/deliver", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def main():
    try:
        stdin = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except Exception:  # noqa: BLE001 - malformed/absent stdin falls back to empty
        stdin = {}
    stop_hook_active = bool(stdin.get("stop_hook_active"))
    # Fail-open across the ENTIRE decision path (fetch + decide + print): a Stop hook
    # must never wedge a session on any error, including an unexpected response shape.
    try:
        mode = os.environ.get("PARLEY_STOP_MODE", "engage")
        if mode == "off":
            # Hook disabled: skip the /deliver call entirely so an externally-managed
            # (e.g. fleet-watched) pane is never double-woken by both hook and watcher.
            sys.exit(0)
        gw = os.environ.get("PARLEY_GW", "http://127.0.0.1:8790")
        token = os.environ.get("PARLEY_TOKEN")
        handle = os.environ.get("PARLEY_AGENT")
        # Self-register this pane so the notifier can wake it on an @mention. Cheap and
        # idempotent; done each turn so a reconnected/renamed pane stays findable.
        tag_pane(handle)
        poll = fetch_deliver(gw, token, handle)
        action = decide(poll, stop_hook_active, mode)
        if action["kind"] == "block":
            print(json.dumps({"decision": "block", "reason": action["reason"]}))
        elif action["kind"] == "notify":
            print(action["text"])
    except Exception:  # noqa: BLE001, S110 - fail-open: never wedge a session
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
