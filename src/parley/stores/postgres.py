import datetime
import os

import asyncpg

from parley.core.identity import real_id
from parley.core.store import self_filter
from parley.core.tokens import new_token


def _lease_ttl():
    """Identity-lease lifetime in seconds (PARLEY_LEASE_TTL_SEC, default 600 / 10 min)."""
    try:
        return max(30, int(os.environ.get("PARLEY_LEASE_TTL_SEC", "600")))
    except (ValueError, TypeError):
        return 600

_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS conversations (
  id text PRIMARY KEY, title text, created_by text,
  created_at timestamptz NOT NULL DEFAULT now(),
  status text NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS conv_members (
  conv_id text NOT NULL, agent_id text NOT NULL,
  joined_at timestamptz NOT NULL DEFAULT now(),
  last_read_id bigint NOT NULL DEFAULT 0,
  delivery_read_id bigint NOT NULL DEFAULT 0,
  PRIMARY KEY (conv_id, agent_id)
);
CREATE TABLE IF NOT EXISTS conv_messages (
  id bigserial PRIMARY KEY, conv_id text NOT NULL,
  from_agent text NOT NULL, body text NOT NULL,
  kind text NOT NULL DEFAULT 'say',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conv_messages_conv_idx ON conv_messages (conv_id, id);
CREATE TABLE IF NOT EXISTS agent_seq (
  box text NOT NULL, name text NOT NULL DEFAULT '',
  n bigint NOT NULL DEFAULT 0, PRIMARY KEY (box, name)
);
CREATE TABLE IF NOT EXISTS agent_tokens (
  token text PRIMARY KEY, box text NOT NULL, label text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_tokens_box_idx ON agent_tokens (box);
CREATE TABLE IF NOT EXISTS agents (
  real_id text PRIMARY KEY, box text NOT NULL,
  name text, job_description text,
  lease_pane text, lease_expires timestamptz,
  first_seen timestamptz NOT NULL DEFAULT now(),
  last_seen timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agents_box_idx ON agents (box);
"""


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


class PostgresStore:
    """Durable multi-writer Store on Postgres (asyncpg). Ported from orchestra's
    board.py: `say` serializes appends per conversation with an advisory lock so
    bigserial ids commit in assignment order (cursor-safe); poll advances the
    per-mode cursor under a per-member FOR UPDATE. All tables live in a dedicated
    schema (search_path) so Parley never collides with other tables in the DB."""

    def __init__(self, pool):
        self._pool = pool
        self.on_message = None
        # Per-process cache of agent_ids already checked for membership seeding, so the
        # inherit-on-first-contact probe runs at most once per agent per process.
        self._seeded: set[str] = set()
        # Bound how long a say waits for the per-room advisory lock. On timeout the
        # transaction aborts BEFORE the insert (nothing written), so the send fails
        # cleanly and is safe to retry instead of hanging into an ambiguous error.
        self._say_lock_timeout_ms = 3000

    @classmethod
    async def connect(cls, dsn, schema="parley"):
        if not schema.replace("_", "").isalnum():
            raise ValueError(f"invalid schema name: {schema!r}")
        # Postgres case-folds the server_settings search_path (an unquoted value) to
        # lowercase, so normalize the name to keep it consistent with the quoted
        # CREATE SCHEMA / CREATE TABLE identifiers (else a mixed-case name would
        # create "Foo" but resolve tables against "foo" and crash at startup).
        schema = schema.lower()

        # timeout=10 so a blackholed DSN fails fast instead of stalling serve on
        # asyncpg's ~60s default (refused connections already fail instantly).
        pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=4, timeout=10,
            server_settings={"search_path": schema})
        async with pool.acquire() as c:
            await c.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            await c.execute(_SCHEMA_DDL)
        return cls(pool)

    async def close(self):
        await self._pool.close()

    async def create_room(self, name, creator, title=None):
        async with self._pool.acquire() as c:
            created = await c.fetchval(
                "INSERT INTO conversations(id,title,created_by) VALUES($1,$2,$3) "
                "ON CONFLICT (id) DO NOTHING RETURNING id", name, title, creator)
            await c.execute(
                "INSERT INTO conv_members(conv_id,agent_id) VALUES($1,$2) "
                "ON CONFLICT (conv_id,agent_id) DO NOTHING", name, creator)
        return {"created": created is not None, "conv": name}

    async def get_room(self, name):
        async with self._pool.acquire() as c:
            r = await c.fetchrow(
                "SELECT id,title,created_by,status FROM conversations WHERE id=$1", name)
        return dict(r) if r else None

    async def _seed_if_new(self, agent_id):
        """Inherit-on-first-contact: the first time a NEW session badge
        ('<real_id>#<n>') is seen with no membership of its own, copy the memberships of
        its siblings (same real_id, other badges) — taking the FURTHEST cursor per room —
        so a reboot's fresh badge keeps the old one's rooms and read position instead of
        looking un-joined and replaying history. Concurrent badges each seed once then
        diverge (own rows), so they never share a mailbox. Idempotent and gated so it runs
        at most once per agent per process; a handle with no badge (rid == agent_id) has
        no parent to inherit and is just marked seen."""
        if not agent_id or agent_id in self._seeded:
            return
        rid = real_id(agent_id)
        if rid and rid != agent_id:
            async with self._pool.acquire() as c:
                has = await c.fetchval(
                    "SELECT 1 FROM conv_members WHERE agent_id=$1 LIMIT 1", agent_id)
                if not has:
                    # split_part(agent_id,'#',1) is the sibling's real_id (a slug has no
                    # '#'); GREATEST via MAX(cursor) per room = the furthest any prior
                    # incarnation reached. ON CONFLICT keeps an existing row untouched.
                    await c.execute(
                        "INSERT INTO conv_members (conv_id, agent_id, last_read_id, "
                        "delivery_read_id) SELECT conv_id, $1, MAX(last_read_id), "
                        "MAX(delivery_read_id) FROM conv_members "
                        "WHERE agent_id <> $1 AND split_part(agent_id, '#', 1) = $2 "
                        "GROUP BY conv_id ON CONFLICT (conv_id, agent_id) DO NOTHING",
                        agent_id, rid)
        self._seeded.add(agent_id)

    async def join(self, name, agent_id):
        await self._seed_if_new(agent_id)
        async with self._pool.acquire() as c:
            if not await c.fetchval("SELECT 1 FROM conversations WHERE id=$1", name):
                return {"joined": False, "exists": False}
            # Start the DELIVERY cursor at the room's current head so the Stop hook does
            # NOT push the whole backlog at a (re-)joiner. Keys on head-at-join-time, so a
            # re-join after a dropped membership is covered. The INTERACTIVE cursor stays
            # at 0 so a deliberate poll can still catch up (or only_new=true for just new).
            head = await c.fetchval(
                "SELECT COALESCE(MAX(id),0) FROM conv_messages WHERE conv_id=$1", name)
            await c.execute(
                "INSERT INTO conv_members(conv_id,agent_id,delivery_read_id) VALUES($1,$2,$3) "
                "ON CONFLICT (conv_id,agent_id) DO NOTHING", name, agent_id, head)
        return {"joined": True, "exists": True}

    async def leave(self, name, agent_id):
        async with self._pool.acquire() as c:
            await c.execute(
                "DELETE FROM conv_members WHERE conv_id=$1 AND agent_id=$2", name, agent_id)
        return {"left": True}

    async def is_member(self, name, agent_id):
        await self._seed_if_new(agent_id)
        async with self._pool.acquire() as c:
            return bool(await c.fetchval(
                "SELECT 1 FROM conv_members WHERE conv_id=$1 AND agent_id=$2", name, agent_id))

    async def members(self, name):
        async with self._pool.acquire() as c:
            rows = await c.fetch(
                "SELECT agent_id FROM conv_members WHERE conv_id=$1 ORDER BY agent_id", name)
        return [r["agent_id"] for r in rows]

    async def say(self, name, agent_id, body, kind="say", enforce_member=True):
        if enforce_member:
            await self._seed_if_new(agent_id)   # a reboot-fresh badge keeps its inherited rooms
        async with self._pool.acquire() as c:
            if enforce_member:
                if not await c.fetchval(
                        "SELECT 1 FROM conv_members WHERE conv_id=$1 AND agent_id=$2",
                        name, agent_id):
                    return {"ok": False, "reason": "not a member — join first"}
            elif not await c.fetchval("SELECT 1 FROM conversations WHERE id=$1", name):
                # Membership-bypass path (system messages): guard room existence so a
                # nonexistent room never gets an orphan message row.
                return {"ok": False, "reason": f"no conversation named '{name}'"}
            try:
                async with c.transaction():
                    # Fail fast if the per-room advisory lock is contended: the timeout
                    # aborts the txn BEFORE the insert, so a busy room can never turn a
                    # send into an ambiguous hang (did it commit?). lock_timeout is a
                    # trusted int (ms), not user input, so formatting it is injection-safe.
                    await c.execute(f"SET LOCAL lock_timeout = {int(self._say_lock_timeout_ms)}")
                    await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))", name)
                    mid = await c.fetchval(
                        "INSERT INTO conv_messages(conv_id,from_agent,body,kind) "
                        "VALUES($1,$2,$3,$4) RETURNING id", name, agent_id, body, kind)
            except asyncpg.PostgresError as e:
                # 55P03 = lock_not_available (lock_timeout fired). Nothing committed; the
                # caller can retry without risking a duplicate.
                if getattr(e, "sqlstate", None) == "55P03":
                    return {"ok": False, "retry": True, "reason":
                            "room is busy (lock timeout); nothing was written, safe to retry"}
                raise
        if self.on_message:
            try:
                res = self.on_message(name, agent_id, mid)
                if hasattr(res, "__await__"):
                    await res
            except Exception:  # noqa: BLE001, S110 - nudge is best-effort
                pass
        return {"ok": True, "id": mid}

    async def next_agent_seq(self, box, slug):
        async with self._pool.acquire() as c:
            return await c.fetchval(
                "INSERT INTO agent_seq(box,name,n) VALUES($1,$2,1) "
                "ON CONFLICT (box,name) DO UPDATE SET n=agent_seq.n+1 RETURNING n", box, slug)

    async def mint_agent_token(self, box, label=None):
        token = new_token()
        async with self._pool.acquire() as c:
            await c.execute(
                "INSERT INTO agent_tokens(token,box,label) VALUES($1,$2,$3)", token, box, label)
        return token

    async def box_for_token(self, token):
        if not token:
            return None
        async with self._pool.acquire() as c:
            return await c.fetchval("SELECT box FROM agent_tokens WHERE token=$1", token)

    async def box_has_token(self, box):
        async with self._pool.acquire() as c:
            return bool(await c.fetchval(
                "SELECT 1 FROM agent_tokens WHERE box=$1 LIMIT 1", box))

    async def _collect(self, agent_id, room, box, advance, box_view, limit=None,
                       only_new=False, exclude=None, newest_first=False):
        # A blank room is an all-rooms sweep, never a literal conv_id="" (which would
        # match nothing and silently return empty while rooms still have unread).
        room = room or None
        await self._seed_if_new(agent_id)   # a reboot-fresh badge inherits its rooms first
        # box_view reuses $3 (agent) in the predicate exactly like board._self_filter;
        # extra is empty and $4 is used below only as the per-room LIMIT.
        pred, _extra = self_filter(agent_id, box, "from_agent", "$3", "$4", box_view=box_view)
        # `exclude` (drop-box/muted rooms) applies ONLY to the all-rooms sweep; naming a
        # room always reads it. A bulk catch-up thus skips chatty drop-boxes instead of
        # burying the live room under their weeks-old backlog.
        eff_exclude = exclude if (exclude and room is None) else frozenset()
        # Per-room cap: drain the OLDEST `limit` unread, leave the rest (cursor only
        # advances to the last RETURNED message), and tag the room with "more": N so a
        # busy backlog can't blow past the MCP output cap. limit<=0/None => no cap.
        cap = limit if (limit and limit > 0) else None
        fetch_lim = (cap + 1) if cap else None   # Postgres: LIMIT NULL means no limit
        # Two cursors, one per delivery path, so the Stop-hook (box_view=True, the
        # catch-all /deliver) can never consume messages out from under the agent's
        # own interactive poll_convs (box_view=False) — the "reach-apple stall" where
        # the hook ate every peer message the agent was polling for. To still avoid
        # the engage-mode echo/answer-loop, the coupling is asymmetric:
        #   * delivery (box_view)  reads + advances ONLY delivery_read_id.
        #   * interactive (handle)  reads last_read_id, and advances BOTH cursors, so a
        #                          message read explicitly is never re-notified by the
        #                          hook. The delivery poll never touches last_read_id.
        # The bare-box catch-all (agent_id == box) is the exception: its row is shared
        # with a handle-less MCP session, so its two cursors stay fully independent (see
        # the advance branch below).
        # only_new (interactive opt-in): read from the furthest of the two cursors, i.e.
        # "what neither the hook nor a prior poll has already given me", so a hook-driven
        # session is not re-served a backlog the Stop-hook already delivered. The DEFAULT
        # stays last_read_id so the no-theft invariant is intact.
        if box_view:
            cursor_col = "delivery_read_id"
        elif only_new:
            cursor_col = "GREATEST(last_read_id, delivery_read_id)"
        else:
            cursor_col = "last_read_id"
        out = []
        # Only a cursor-advancing poll needs to serialize (FOR UPDATE) on the member
        # rows; a read-only peek takes no lock so it never blocks concurrent polls.
        lock = " FOR UPDATE" if advance else ""
        async with self._pool.acquire() as c, c.transaction():
            members = await c.fetch(
                f"SELECT conv_id,{cursor_col} AS cursor FROM conv_members "
                "WHERE agent_id=$1 AND ($2::text IS NULL OR conv_id=$2) "
                f"ORDER BY conv_id{lock}", agent_id, room)
            for m in members:
                if m["conv_id"] in eff_exclude:
                    continue
                if box_view:
                    # Hook delivery is bounded and one-shot: show at most `dcap` of the
                    # NEWEST unread and catch the delivery cursor up to the room HEAD, so a
                    # backlog floods a turn at most once (never the whole history, never
                    # drained over many turns). Skipped messages stay readable via the
                    # interactive poll (last_read_id is untouched). dcap is always set.
                    dcap = cap or 10
                    nrows = await c.fetch(
                        "SELECT id,from_agent,body,created_at FROM conv_messages "
                        f"WHERE conv_id=$1 AND id>$2 AND {pred} ORDER BY id DESC LIMIT $4::int",
                        m["conv_id"], m["cursor"], agent_id, dcap)
                    if not nrows:
                        continue
                    total = int(await c.fetchval(
                        f"SELECT count(*) FROM conv_messages "
                        f"WHERE conv_id=$1 AND id>$2 AND {pred}",
                        m["conv_id"], m["cursor"], agent_id))
                    nrows = list(reversed(nrows))   # newest `dcap`, chronological order
                    bmore = max(0, total - len(nrows))
                    if advance:
                        head = await c.fetchval(
                            "SELECT COALESCE(MAX(id),0) FROM conv_messages WHERE conv_id=$1",
                            m["conv_id"])
                        await c.execute(
                            "UPDATE conv_members SET delivery_read_id=$3 "
                            "WHERE conv_id=$1 AND agent_id=$2", m["conv_id"], agent_id, head)
                    entry = {"conv": m["conv_id"], "messages": [
                        {"from": r["from_agent"], "body": r["body"],
                         "at": _iso(r["created_at"])} for r in nrows]}
                    if bmore:
                        entry["more"] = bmore
                    out.append(entry)
                    continue
                if newest_first:
                    # Catch-up-to-now (interactive opt-in): return the NEWEST `cap`
                    # unread (chronological) and jump the read cursor to the room HEAD,
                    # so "catch me up" lands at the present instead of paging up through
                    # weeks of oldest-first backlog. Older unread passed over are reported
                    # as "skipped": N (they are marked read, not retrievable by a later
                    # poll — this is the deliberate cost of jumping to now). cap None
                    # (limit=0) means no cap, so newest == all and nothing is skipped.
                    nrows = await c.fetch(
                        "SELECT id,from_agent,body,created_at FROM conv_messages "
                        f"WHERE conv_id=$1 AND id>$2 AND {pred} ORDER BY id DESC LIMIT $4::int",
                        m["conv_id"], m["cursor"], agent_id, cap)
                    if not nrows:
                        continue
                    nrows = list(reversed(nrows))   # newest `cap`, chronological order
                    skipped = 0
                    if cap:
                        total = int(await c.fetchval(
                            f"SELECT count(*) FROM conv_messages "
                            f"WHERE conv_id=$1 AND id>$2 AND {pred}",
                            m["conv_id"], m["cursor"], agent_id))
                        skipped = max(0, total - len(nrows))
                    if advance:
                        head = await c.fetchval(
                            "SELECT COALESCE(MAX(id),0) FROM conv_messages WHERE conv_id=$1",
                            m["conv_id"])
                        if agent_id == box:
                            await c.execute(
                                "UPDATE conv_members SET last_read_id=$3 "
                                "WHERE conv_id=$1 AND agent_id=$2", m["conv_id"], agent_id, head)
                        else:
                            await c.execute(
                                "UPDATE conv_members SET last_read_id=$3, "
                                "delivery_read_id=GREATEST(delivery_read_id,$3) "
                                "WHERE conv_id=$1 AND agent_id=$2", m["conv_id"], agent_id, head)
                    entry = {"conv": m["conv_id"], "messages": [
                        {"from": r["from_agent"], "body": r["body"],
                         "at": _iso(r["created_at"])} for r in nrows]}
                    if skipped:
                        entry["skipped"] = skipped
                    out.append(entry)
                    continue
                rows = await c.fetch(
                    "SELECT id,from_agent,body,created_at FROM conv_messages "
                    f"WHERE conv_id=$1 AND id>$2 AND {pred} ORDER BY id LIMIT $4::int",
                    m["conv_id"], m["cursor"], agent_id, fetch_lim)
                if not rows:
                    continue
                more = 0
                if cap and len(rows) > cap:
                    rows = rows[:cap]
                    more = int(await c.fetchval(
                        f"SELECT count(*) FROM conv_messages "
                        f"WHERE conv_id=$1 AND id>$2 AND {pred}",
                        m["conv_id"], rows[-1]["id"], agent_id))
                if advance:
                    if box_view:
                        await c.execute(
                            "UPDATE conv_members SET delivery_read_id=$3 "
                            "WHERE conv_id=$1 AND agent_id=$2",
                            m["conv_id"], agent_id, rows[-1]["id"])
                    elif agent_id == box:
                        # Bare-box catch-all: its row is shared with a handle-less MCP
                        # session, so the two cursors stay fully independent (interactive
                        # never touches the delivery cursor).
                        await c.execute(
                            "UPDATE conv_members SET last_read_id=$3 "
                            "WHERE conv_id=$1 AND agent_id=$2",
                            m["conv_id"], agent_id, rows[-1]["id"])
                    else:
                        # Per-session handle: couple asymmetrically — an explicit read
                        # also advances the delivery cursor so the Stop-hook won't
                        # re-notify what was just read (no echo/answer-loop).
                        await c.execute(
                            "UPDATE conv_members SET last_read_id=$3, "
                            "delivery_read_id=GREATEST(delivery_read_id,$3) "
                            "WHERE conv_id=$1 AND agent_id=$2",
                            m["conv_id"], agent_id, rows[-1]["id"])
                entry = {"conv": m["conv_id"], "messages": [
                    {"from": r["from_agent"], "body": r["body"],
                     "at": _iso(r["created_at"])} for r in rows]}
                if more:
                    entry["more"] = more
                out.append(entry)
        return out

    async def poll(self, agent_id, room=None, box=None, box_view=False, limit=None,
                   only_new=False, exclude=None, newest_first=False):
        return await self._collect(agent_id, room, box, advance=True,
                                   box_view=box_view, limit=limit, only_new=only_new,
                                   exclude=exclude, newest_first=newest_first)

    async def peek(self, agent_id, room=None, box=None, box_view=False, limit=None,
                   only_new=False, exclude=None, newest_first=False):
        return await self._collect(agent_id, room, box, advance=False,
                                   box_view=box_view, limit=limit, only_new=only_new,
                                   exclude=exclude, newest_first=newest_first)

    async def recent(self, agent_id, room, limit=20):
        # The caller's OWN latest messages in a room (newest first), so a sender can
        # verify what landed after an ambiguous error. peek/poll never show own messages.
        # Each message is annotated with per-recipient delivery (received_by / pending):
        # a member has RECEIVED it if either cursor is at or past its id (delivered by the
        # hook, read explicitly, or caught-up-past at join) — so a sender can SEE a message
        # that committed but never reached someone, instead of learning it days later.
        lim = limit if (limit and limit > 0) else 20
        async with self._pool.acquire() as c:
            rows = await c.fetch(
                "SELECT id,body,created_at FROM conv_messages "
                "WHERE conv_id=$1 AND from_agent=$2 ORDER BY id DESC LIMIT $3",
                room, agent_id, lim)
            mrows = await c.fetch(
                "SELECT agent_id, GREATEST(last_read_id, delivery_read_id) AS cur "
                "FROM conv_members WHERE conv_id=$1 AND agent_id<>$2", room, agent_id)
        others = [(m["agent_id"], m["cur"]) for m in mrows]
        return [{"id": r["id"], "body": r["body"], "at": _iso(r["created_at"]),
                 "received_by": [a for a, cur in others if cur >= r["id"]],
                 "pending": [a for a, cur in others if cur < r["id"]]}
                for r in rows]

    async def list_rooms(self, agent_id, box=None):
        await self._seed_if_new(agent_id)
        pred, _extra = self_filter(agent_id, box, "x.from_agent", "$1", "$2")
        async with self._pool.acquire() as c:
            rows = await c.fetch(
                "SELECT m.conv_id AS conv, "
                "(SELECT count(*) FROM conv_messages x WHERE x.conv_id=m.conv_id "
                f" AND x.id>m.last_read_id AND {pred}) AS unread "
                "FROM conv_members m WHERE m.agent_id=$1 ORDER BY m.conv_id", agent_id)
        return [{"conv": r["conv"], "unread": int(r["unread"])} for r in rows]

    async def all_rooms(self):
        async with self._pool.acquire() as c:
            rows = await c.fetch(
                "SELECT cm.conv_id AS conv, count(*) AS members, "
                "(SELECT count(*) FROM conv_messages x WHERE x.conv_id=cm.conv_id) AS messages, "
                "co.title AS title "
                "FROM conv_members cm LEFT JOIN conversations co ON co.id=cm.conv_id "
                "GROUP BY cm.conv_id, co.title ORDER BY cm.conv_id")
        return [{"conv": r["conv"], "members": int(r["members"]),
                 "messages": int(r["messages"]), "title": r["title"]} for r in rows]

    async def box_rooms(self, box):
        async with self._pool.acquire() as c:
            rows = await c.fetch(
                "SELECT DISTINCT conv_id FROM conv_members "
                "WHERE agent_id=$1 OR agent_id LIKE $1 || '-%' ORDER BY conv_id", box)
        return [r["conv_id"] for r in rows]

    async def checkin(self, box, real_id_req, name, job_description, pane_id,
                      resume=False, legacy_handle=None):
        """Claim or negotiate a stable real_id, (re)start its ~10-min lease, assign a #N
        badge, mirror name+job_description (Tyotor-authoritative overwrite), and return the
        handle + the real_id's current rooms. If the (negotiated) real_id has no membership
        yet and legacy_handle is given, seed membership+cursors from that old handle — so a
        RENAMED agent keeps its rooms. Negotiation (base -> base-2/-3) only fires when a
        LIVE lease on base is held by a different pane."""
        now = datetime.datetime.now(datetime.UTC)
        exp = now + datetime.timedelta(seconds=_lease_ttl())
        base = real_id_req
        async with self._pool.acquire() as c, c.transaction():
            effective = None
            for cand in [base] + [f"{base}-{i}" for i in range(2, 50)]:
                row = await c.fetchrow(
                    "SELECT lease_pane, lease_expires FROM agents WHERE real_id=$1 FOR UPDATE", cand)
                live = bool(row and row["lease_expires"] and row["lease_expires"] > now)
                mine = bool(row and row["lease_pane"] == pane_id)
                if row is None or not live or mine:
                    effective = cand
                    break
            effective = effective or base
            negotiated = effective != base
            # Mint a badge strictly ABOVE every badge this real_id has ever used — both the
            # agent_seq counter AND badges the launchers already minted into conv_members
            # (with real, often stale, memberships). A naive n+1 could land on such a badge;
            # the fresh handle would then look already-joined, so _seed_if_new skips it and
            # the agent inherits the OLD badge's rooms/cursors instead of the newest sibling's.
            cur_n = await c.fetchval(
                "SELECT n FROM agent_seq WHERE box=$1 AND name=$2", box, effective) or 0
            mb_members = await c.fetchval(
                "SELECT COALESCE(MAX(NULLIF(split_part(agent_id,'#',2),'')::int),0) "
                "FROM conv_members WHERE split_part(agent_id,'#',1)=$1", effective) or 0
            badge = max(int(cur_n), int(mb_members)) + 1
            await c.execute(
                "INSERT INTO agent_seq(box,name,n) VALUES($1,$2,$3) "
                "ON CONFLICT (box,name) DO UPDATE SET n=EXCLUDED.n", box, effective, badge)
            handle = f"{effective}#{badge}"
            if legacy_handle:
                has = await c.fetchval(
                    "SELECT 1 FROM conv_members WHERE split_part(agent_id,'#',1)=$1 LIMIT 1", effective)
                if not has:
                    await c.execute(
                        "INSERT INTO conv_members (conv_id, agent_id, last_read_id, delivery_read_id) "
                        "SELECT conv_id, $1, MAX(last_read_id), MAX(delivery_read_id) FROM conv_members "
                        "WHERE split_part(agent_id,'#',1)=$2 GROUP BY conv_id "
                        "ON CONFLICT (conv_id, agent_id) DO NOTHING", handle, real_id(legacy_handle))
            # Seed the fresh badge from its siblings NOW (see SqliteStore.checkin): the badge
            # is above every existing one, so this handle has no rows yet; MAX(cursor) per room
            # mirrors _seed_if_new and makes the returned rooms list correct immediately.
            await c.execute(
                "INSERT INTO conv_members (conv_id, agent_id, last_read_id, delivery_read_id) "
                "SELECT conv_id, $1, MAX(last_read_id), MAX(delivery_read_id) FROM conv_members "
                "WHERE agent_id <> $1 AND split_part(agent_id,'#',1)=$2 GROUP BY conv_id "
                "ON CONFLICT (conv_id, agent_id) DO NOTHING", handle, effective)
            self._seeded.add(handle)
            await c.execute(
                "INSERT INTO agents (real_id, box, name, job_description, lease_pane, lease_expires, last_seen) "
                "VALUES ($1,$2,$3,$4,$5,$6, now()) ON CONFLICT (real_id) DO UPDATE SET "
                "name=EXCLUDED.name, job_description=EXCLUDED.job_description, "
                "lease_pane=EXCLUDED.lease_pane, lease_expires=EXCLUDED.lease_expires, last_seen=now()",
                effective, box, name, job_description, pane_id, exp)
            rooms = await c.fetch(
                "SELECT m.conv_id, (SELECT count(*) FROM conv_messages x WHERE x.conv_id=m.conv_id "
                " AND x.id>m.last_read_id AND x.from_agent<>m.agent_id) AS unread "
                "FROM conv_members m WHERE m.agent_id=$1 ORDER BY m.conv_id", handle)
        return {"handle": handle, "real_id": effective, "badge": int(badge),
                "negotiated": negotiated, "lease_expires": _iso(exp),
                "rooms": [{"conv": r["conv_id"], "unread": int(r["unread"])} for r in rooms]}

    async def heartbeat(self, box, real_id_req, pane_id):
        now = datetime.datetime.now(datetime.UTC)
        exp = now + datetime.timedelta(seconds=_lease_ttl())
        async with self._pool.acquire() as c:
            row = await c.fetchrow(
                "SELECT lease_pane, lease_expires FROM agents WHERE real_id=$1", real_id_req)
            if not row:
                return {"ok": False, "reason": "no such agent; checkin first"}
            live = bool(row["lease_expires"] and row["lease_expires"] > now)
            if live and row["lease_pane"] != pane_id:
                return {"ok": False, "reason": "lease held by another pane; re-checkin"}
            await c.execute(
                "UPDATE agents SET lease_pane=$2, lease_expires=$3, last_seen=now() WHERE real_id=$1",
                real_id_req, pane_id, exp)
        return {"ok": True, "lease_expires": _iso(exp)}

    async def release(self, box, real_id_req, pane_id):
        async with self._pool.acquire() as c:
            row = await c.fetchrow("SELECT lease_pane FROM agents WHERE real_id=$1", real_id_req)
            if row and row["lease_pane"] == pane_id:
                await c.execute(
                    "UPDATE agents SET lease_expires=now(), lease_pane=NULL WHERE real_id=$1", real_id_req)
                return {"ok": True}
        return {"ok": False, "reason": "not the lease holder"}

    async def set_agent_meta(self, box, real_id_req, name, job_description):
        async with self._pool.acquire() as c:
            await c.execute(
                "INSERT INTO agents (real_id, box, name, job_description, last_seen) "
                "VALUES ($1,$2,$3,$4, now()) ON CONFLICT (real_id) DO UPDATE SET "
                "name=EXCLUDED.name, job_description=EXCLUDED.job_description, last_seen=now()",
                real_id_req, box, name, job_description)
        return {"ok": True}

    async def get_agent_meta(self, real_id_req):
        async with self._pool.acquire() as c:
            row = await c.fetchrow(
                "SELECT real_id, box, name, job_description, lease_expires, last_seen "
                "FROM agents WHERE real_id=$1", real_id_req)
        if not row:
            return None
        now = datetime.datetime.now(datetime.UTC)
        return {"real_id": row["real_id"], "box": row["box"], "name": row["name"],
                "job_description": row["job_description"],
                "lease_expires": _iso(row["lease_expires"]) if row["lease_expires"] else None,
                "last_seen": _iso(row["last_seen"]) if row["last_seen"] else None,
                "live": bool(row["lease_expires"] and row["lease_expires"] > now)}

    async def box_room_unread(self, box):
        """Every handle of a box ('<box>' or '<box>-*') with its rooms + unread, in one
        READ-ONLY query (no cursor or row writes), for the batched /box/rooms poll. unread
        counts messages past each member's last_read_id, excluding its own (same rule as
        list_rooms). Does NOT trigger inherit-on-first-contact seeding."""
        async with self._pool.acquire() as c:
            rows = await c.fetch(
                "SELECT m.agent_id, m.conv_id, "
                "(SELECT count(*) FROM conv_messages x WHERE x.conv_id=m.conv_id "
                " AND x.id>m.last_read_id AND x.from_agent<>m.agent_id) AS unread "
                "FROM conv_members m WHERE m.agent_id=$1 OR m.agent_id LIKE $1 || '-%' "
                "ORDER BY m.agent_id, m.conv_id", box)
        return [{"agent_id": r["agent_id"], "conv": r["conv_id"], "unread": int(r["unread"])}
                for r in rows]
