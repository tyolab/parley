"""The wake action the notifier runs for each nudge: a desktop toast, and — when the
message @mentions an agent running on THIS box — a gentle `/catchup` injected into
that agent's session so it replies without a human poking it.

A session self-registers by tagging its tmux pane with the `@parley_agent` user
option set to its real_id (the Stop hook does this each turn). `discover_pane` finds
the pane by that tag across every tmux socket; `send_catchup` types `/catchup` into
it. Everything is best-effort: a missing tmux, a missing pane, or no desktop just
degrades to "toast only" and never raises."""
import glob
import os
import re
import shutil
import subprocess

_BADGE_RE = re.compile(r"#\d+$")


def _tmux_bin():
    """Resolve the tmux executable. A notifier under launchd/systemd runs with a
    minimal PATH that often excludes Homebrew (/opt/homebrew/bin, /usr/local/bin),
    so fall back to common locations (and $PARLEY_TMUX) rather than relying on PATH."""
    return (os.environ.get("PARLEY_TMUX")
            or shutil.which("tmux")
            or next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux",
                                 "/usr/bin/tmux", "/bin/tmux") if os.path.exists(p)), None)
            or "tmux")


def perform_wake(to, frm, room, box, *, toast, discover, send):
    """Toast always; if `to` is a real target, find its pane and send the catch-up.

    Pure orchestration: `toast`, `discover` (real_id -> target or None) and `send`
    (target -> None) are injected so this is testable without tmux or a desktop.
    Returns the discovered target (or None)."""
    label = f"{frm} in {room}"
    if to:
        label += f"  ->  @{to}"
    toast(label)
    if not to:
        return None
    target = discover(to)
    if target is None:
        return None
    send(target)
    return target


# ---- real implementations (tmux + notify-send), all best-effort ----

def _tmux_sockets():
    """Full paths of every tmux socket for this user. tmux keeps sockets under
    `<dir>/tmux-<uid>/` where <dir> is $TMUX_TMPDIR, else $TMPDIR (macOS uses a
    per-user /var/folders/... dir), else /tmp (Linux). We scan all candidates and
    address sockets by full path (`tmux -S`) so discovery works on Linux and macOS
    regardless of where the agent's server lives."""
    uid = os.getuid()
    dirs = []
    for d in (os.environ.get("TMUX_TMPDIR"), os.environ.get("TMPDIR"), "/tmp"):
        if d:
            p = os.path.join(d, f"tmux-{uid}")
            if p not in dirs:
                dirs.append(p)
    socks = []
    for d in dirs:
        socks.extend(glob.glob(d + "/*"))
    return sorted(set(socks))


def discover_pane(real_id):
    """(socket_path, pane_id) of the pane tagged `@parley_agent == real_id`, or None.
    Scans every tmux socket so an agent is found whatever server hosts its session."""
    want = _BADGE_RE.sub("", real_id or "")
    if not want:
        return None
    for sock in _tmux_sockets():
        try:
            out = subprocess.run(
                [_tmux_bin(), "-S", sock, "list-panes", "-a", "-F",
                 "#{pane_id}\t#{@parley_agent}"],
                capture_output=True, text=True, timeout=3).stdout
        except Exception:  # noqa: BLE001 - a dead/again-busy socket is just skipped
            continue
        for line in out.splitlines():
            pane, _, tag = line.partition("\t")
            if tag and _BADGE_RE.sub("", tag) == want:
                return (sock, pane)
    return None


def send_catchup(target, text="/catchup"):
    """Type `text` then Enter into the pane. `-l` sends it literally so a leading '/'
    is not read as a tmux command, and Enter is a separate key so it submits."""
    sock, pane = target
    try:
        subprocess.run([_tmux_bin(), "-S", sock, "send-keys", "-t", pane, "-l", text],
                       capture_output=True, timeout=3)
        subprocess.run([_tmux_bin(), "-S", sock, "send-keys", "-t", pane, "Enter"],
                       capture_output=True, timeout=3)
    except Exception:  # noqa: BLE001, S110 - best-effort; a failed inject must not crash the notifier
        pass


def desktop_toast(label):
    """Best-effort desktop toast across platforms: notify-send (Linux/libnotify),
    terminal-notifier (macOS, if installed), then osascript (macOS built-in). The
    first one that exists and succeeds wins; no desktop just means toast is skipped."""
    import shutil
    attempts = []
    if shutil.which("notify-send"):
        attempts.append(["notify-send", "Parley", label])
    if shutil.which("terminal-notifier"):
        attempts.append(["terminal-notifier", "-title", "Parley", "-message", label])
    if shutil.which("osascript"):
        safe = label.replace('"', "'")
        attempts.append(["osascript", "-e",
                         f'display notification "{safe}" with title "Parley"'])
    for cmd in attempts:
        try:
            if subprocess.run(cmd, capture_output=True, timeout=3).returncode == 0:
                return
        except Exception:  # noqa: BLE001 - try the next toast backend
            continue


def run_cli(to, frm, room, box):
    """Entry point for the `parley wake` subcommand."""
    perform_wake(to, frm, room, box,
                 toast=desktop_toast, discover=discover_pane, send=send_catchup)
