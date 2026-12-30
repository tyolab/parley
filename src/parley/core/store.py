import fnmatch
import os
import re
from typing import Protocol

# Bare mention tokens that address the WHOLE room rather than a single handle.
# '@all heads up' wakes every member except the sender. Matched case-insensitively
# on the bare token only, so a real handle like '@work3-agent-all' is unaffected
# (a real_id is always '<box>' or '<box>-agent-<slug>', never a bare word).
BROADCAST_TOKENS = {"all", "everyone", "room", "here", "channel"}


def _is_glob(tok: str) -> bool:
    """A mention written as a wildcard pattern ('@work3-*', '@*-agent-reach')."""
    return "*" in tok or "?" in tok


def muted_rooms() -> set[str]:
    """Rooms excluded from a no-arg (bulk) catch-up poll/peek and from Stop-hook push:
    chatty drop-boxes an agent posts TO but should not be flooded BY (e.g. the feedback
    room). They stay fully readable by NAMING the room explicitly; only the all-rooms
    sweep skips them, so a weeks-old drop-box backlog can't bury the live conversation.
    Comma-separated; override via PARLEY_NO_PUSH_ROOMS (empty string disables muting)."""
    return {r.strip() for r in
            os.environ.get("PARLEY_NO_PUSH_ROOMS", "parley-feedback").split(",")
            if r.strip()}

# A mention is '@' at the start or after whitespace, then a handle (box, box-slug,
# or box-slug#N) OR a wildcard pattern ('@work3-*', '@*-agent-reach'). Requiring the
# leading boundary stops email addresses (foo@bar.com) from registering as mentions.
# '*' and '?' are allowed (incl. as the first char, for '@*-reach') so glob mentions
# survive extraction intact; fnmatch interprets them in mention_targets.
_MENTION_RE = re.compile(r"(?:^|\s)@([A-Za-z0-9*?][\w.#*?-]*)")


def extract_mentions(text: str) -> list[str]:
    """The @handles mentioned in `text`, deduped and in first-seen order. A trailing
    sentence dot is trimmed (so '@alice.' yields 'alice')."""
    seen: list[str] = []
    for m in _MENTION_RE.finditer(text or ""):
        h = m.group(1).rstrip(".")
        if h and h not in seen:
            seen.append(h)
    return seen


def mention_targets(body: str, members, sender: str) -> list[str]:
    """The real_ids of room MEMBERS to wake for the @mentions in `body`, minus the sender.

    Three mention forms resolve against the room's members:
    - exact handle ('@work3-agent-reach', with or without a '#N' badge) -> that member,
      matched on real_id (badge stripped) so it lands on whichever session the agent
      currently runs;
    - broadcast token ('@all'/'@everyone'/'@room'/'@here'/'@channel', case-insensitive)
      -> every member;
    - glob pattern ('@work3-*', '@*-agent-reach') -> members whose real_id matches
      (fnmatch, case-insensitive).
    The sender is always removed, even when a broadcast/glob would include them. A plain
    handle that matches no member is NOT a target (it cannot be delivered; the say
    handler reports it via `unknown_mentions`). Sorted + deduped for a stable nudge.

    Note on storms: a broadcast can wake many agents at once, but each wake still passes
    the notifier's per-target rate cap (default 4 wakes / 45 s per agent), so an @all
    ping-pong self-limits within a couple of rounds rather than running away."""
    from parley.core.identity import real_id
    me = real_id(sender)
    member_ids = [real_id(m) for m in members]
    hit: set[str] = set()
    for raw in extract_mentions(body):
        tok = real_id(raw)
        if tok.lower() in BROADCAST_TOKENS:
            hit.update(member_ids)
        elif _is_glob(tok):
            pat = tok.lower()
            hit.update(m for m in member_ids if fnmatch.fnmatchcase(m.lower(), pat))
        elif tok in member_ids:
            hit.add(tok)
    hit.discard(me)
    return sorted(hit)


def unknown_mentions(body: str, members, sender: str) -> list[str]:
    """@mentions that name a specific handle which is NOT a member of the room — the
    'you addressed someone who isn't here' case the say handler flags. Broadcast tokens
    and glob patterns are never 'unknown' (a broadcast resolves to the members; a glob
    that matches nobody is a deliberately empty set, not a typo'd handle). The sender is
    excluded. Compared on real_id so '@alice' is not flagged merely because the member
    carries a badge ('alice#2'). Returns the handles as written, first-seen order."""
    from parley.core.identity import real_id
    me = real_id(sender)
    member_ids = {real_id(m) for m in members}
    out: list[str] = []
    for raw in extract_mentions(body):
        tok = real_id(raw)
        if tok.lower() in BROADCAST_TOKENS or _is_glob(tok):
            continue
        if tok == me or tok in member_ids:
            continue
        if raw not in out:
            out.append(raw)
    return out


def self_filter(agent_id: str, box: str | None, col: str,
                agent_ph: str, box_ph: str, box_view: bool = False) -> tuple[str, list]:
    """Build the predicate for messages the caller must NOT receive, plus extra
    positional args (empty here; reserved for the Postgres adapter in Plan 4).

    Default (box_view=False): exclude ONLY the exact-self identity, so any two
    distinct identities hear each other — including the bare-box root ('<box>') and
    a same-box session ('<box>-*'). This is the invariant for interactive
    conversation. It deliberately diverges from orchestra's board._self_filter,
    which also made the bare-box root deaf to its own sessions and caused a live bug.

    box_view=True is the Layer-1 catch-all DELIVERY mode (used later by the Stop-hook,
    which polls as the bare box): additionally suppress the box's own '<box>-*'
    sessions so the catch-all never re-injects session chatter. Only the delivery
    poll opts in; interactive poll/peek/list never do.

    `col` is the from-column; `agent_ph`/`box_ph` are the dialect placeholders (for
    sqlite use ':agent'/':box' named params so the reused agent placeholder is legal)."""
    if box_view and box and agent_id == box:
        return f"{col}<>{agent_ph} AND {col} NOT LIKE {agent_ph} || '-%'", []
    return f"{col}<>{agent_ph}", []


class Store(Protocol):
    async def create_room(self, name: str, creator: str, title: str | None = None) -> dict: ...
    async def get_room(self, name: str) -> dict | None: ...
    async def join(self, name: str, agent_id: str) -> dict: ...
    async def leave(self, name: str, agent_id: str) -> dict: ...
    async def say(self, name: str, agent_id: str, body: str, kind: str = "say",
                  enforce_member: bool = True) -> dict: ...
    async def is_member(self, name: str, agent_id: str) -> bool: ...
    async def members(self, name: str) -> list[str]: ...
    async def poll(self, agent_id: str, room: str | None = None, box: str | None = None,
                   box_view: bool = False, limit: int | None = None,
                   only_new: bool = False) -> list[dict]: ...
    async def peek(self, agent_id: str, room: str | None = None, box: str | None = None,
                   box_view: bool = False, limit: int | None = None,
                   only_new: bool = False) -> list[dict]: ...
    async def recent(self, agent_id: str, room: str, limit: int = 20) -> list[dict]: ...
    async def list_rooms(self, agent_id: str, box: str | None = None) -> list[dict]: ...
    async def all_rooms(self) -> list[dict]: ...
    async def box_rooms(self, box: str) -> list[str]: ...
    async def next_agent_seq(self, box: str, slug: str) -> int: ...
    async def mint_agent_token(self, box: str, label: str | None = None) -> str: ...
    async def box_for_token(self, token: str) -> str | None: ...
    async def box_has_token(self, box: str) -> bool: ...
    async def close(self) -> None: ...
