import asyncio
import datetime
import os

import aiosqlite

from parley.core.identity import real_id
from parley.core.store import self_filter
from parley.core.tokens import new_token


def _lease_ttl():
    try:
        return max(30, int(os.environ.get("PARLEY_LEASE_TTL_SEC", "600")))
    except (ValueError, TypeError):
        return 600


def _iso_in(seconds):
    return (datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(seconds=seconds)).isoformat()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  id         TEXT PRIMARY KEY,
  title      TEXT,
  created_by TEXT,
  created_at TEXT NOT NULL,
  status     TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS conv_members (
  conv_id          TEXT NOT NULL,
  agent_id         TEXT NOT NULL,
  joined_at        TEXT NOT NULL,
  last_read_id     INTEGER NOT NULL DEFAULT 0,
  delivery_read_id INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (conv_id, agent_id)
);
CREATE TABLE IF NOT EXISTS conv_messages (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  conv_id    TEXT NOT NULL,
  from_agent TEXT NOT NULL,
  body       TEXT NOT NULL,
  kind       TEXT NOT NULL DEFAULT 'say',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS conv_messages_conv_idx ON conv_messages (conv_id, id);
CREATE TABLE IF NOT EXISTS agent_seq (
  box  TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  n    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (box, name)
);
CREATE TABLE IF NOT EXISTS agent_tokens (
  token      TEXT PRIMARY KEY,
  box        TEXT NOT NULL,
  label      TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_tokens_box_idx ON agent_tokens (box);
CREATE TABLE IF NOT EXISTS agents (
  real_id         TEXT PRIMARY KEY,
  box             TEXT NOT NULL,
  name            TEXT,
  job_description TEXT,
  lease_pane      TEXT,
  lease_expires   TEXT,
  first_seen      TEXT NOT NULL,
  last_seen       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agents_box_idx ON agents (box);
"""


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class SqliteStore:
    def __init__(self, db: aiosqlite.Connection):
        self._db = db
        self._wlock = asyncio.Lock()
        # Per-process cache: the inherit-on-first-contact probe runs once per agent.
        self._seeded: set[str] = set()
        self.on_message = None  # optional async(conv, frm, mid) nudge hook (used by a later plan)

    @classmethod
    async def connect(cls, path: str = ":memory:") -> "SqliteStore":
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys=ON")
        await db.executescript(_SCHEMA)
        # Migration: a DB created before the delivery cursor landed has a
        # conv_members table without `delivery_read_id`. CREATE TABLE IF NOT EXISTS
        # won't add it, so every box_view delivery path (/deliver, Stop-hook,
        # notifier) would crash. Add the column in place if it is missing.
        cur = await db.execute("PRAGMA table_info(conv_members)")
        cols = {r["name"] for r in await cur.fetchall()}
        if "delivery_read_id" not in cols:
            await db.execute("ALTER TABLE conv_members ADD COLUMN "
                             "delivery_read_id INTEGER NOT NULL DEFAULT 0")
        await db.commit()
        return cls(db)

    async def close(self) -> None:
        await self._db.close()

    async def create_room(self, name, creator, title=None):
        async with self._wlock:
            cur = await self._db.execute(
                "INSERT OR IGNORE INTO conversations(id,title,created_by,created_at) "
                "VALUES(?,?,?,?)", (name, title, creator, _now()))
            created = cur.rowcount > 0
            await self._db.execute(
                "INSERT OR IGNORE INTO conv_members(conv_id,agent_id,joined_at) VALUES(?,?,?)",
                (name, creator, _now()))
            await self._db.commit()
        return {"created": created, "conv": name}

    async def get_room(self, name):
        cur = await self._db.execute(
            "SELECT id,title,created_by,status FROM conversations WHERE id=?", (name,))
        r = await cur.fetchone()
        return dict(r) if r else None

    async def _seed_if_new(self, agent_id):
        """Inherit-on-first-contact (see PostgresStore._seed_if_new): the first time a new
        session badge is seen with no membership of its own, copy its siblings' rooms with
        the furthest cursor per room, so a reboot's fresh badge keeps the old one's rooms
        and read position. Idempotent, once per agent per process; must not be called while
        holding self._wlock (it takes it itself)."""
        if not agent_id or agent_id in self._seeded:
            return
        rid = real_id(agent_id)
        if rid and rid != agent_id:
            async with self._wlock:
                cur = await self._db.execute(
                    "SELECT 1 FROM conv_members WHERE agent_id=? LIMIT 1", (agent_id,))
                if not await cur.fetchone():
                    # substr(agent_id||'#',1,instr(agent_id||'#','#')-1) is the sibling's
                    # real_id (a slug has no '#'); MAX(cursor) per room = furthest reached.
                    await self._db.execute(
                        "INSERT OR IGNORE INTO conv_members "
                        "(conv_id, agent_id, joined_at, last_read_id, delivery_read_id) "
                        "SELECT conv_id, ?, ?, MAX(last_read_id), MAX(delivery_read_id) "
                        "FROM conv_members WHERE agent_id <> ? AND "
                        "substr(agent_id||'#',1,instr(agent_id||'#','#')-1) = ? "
                        "GROUP BY conv_id",
                        (agent_id, _now(), agent_id, rid))
                    await self._db.commit()
        self._seeded.add(agent_id)

    async def join(self, name, agent_id):
        await self._seed_if_new(agent_id)
        cur = await self._db.execute("SELECT 1 FROM conversations WHERE id=?", (name,))
        if not await cur.fetchone():
            return {"joined": False, "exists": False}
        async with self._wlock:
            # Start the DELIVERY cursor at the room's current head so the Stop hook does
            # NOT push the whole backlog at a (re-)joiner. This keys on head-at-join-time,
            # not "is this a new member", so a re-join after a dropped membership is
            # covered too. The INTERACTIVE cursor stays at 0 so a deliberate poll can
            # still catch up on history (or poll_convs(only_new=true) for just the new).
            hc = await self._db.execute(
                "SELECT COALESCE(MAX(id),0) AS h FROM conv_messages WHERE conv_id=?", (name,))
            head = (await hc.fetchone())["h"]
            await self._db.execute(
                "INSERT OR IGNORE INTO conv_members(conv_id,agent_id,joined_at,delivery_read_id) "
                "VALUES(?,?,?,?)", (name, agent_id, _now(), head))
            await self._db.commit()
        return {"joined": True, "exists": True}

    async def leave(self, name, agent_id):
        async with self._wlock:
            await self._db.execute(
                "DELETE FROM conv_members WHERE conv_id=? AND agent_id=?", (name, agent_id))
            await self._db.commit()
        return {"left": True}

    async def is_member(self, name, agent_id):
        await self._seed_if_new(agent_id)
        cur = await self._db.execute(
            "SELECT 1 FROM conv_members WHERE conv_id=? AND agent_id=?", (name, agent_id))
        return (await cur.fetchone()) is not None

    async def members(self, name):
        cur = await self._db.execute(
            "SELECT agent_id FROM conv_members WHERE conv_id=? ORDER BY agent_id", (name,))
        return [r["agent_id"] for r in await cur.fetchall()]

    async def say(self, name, agent_id, body, kind="say", enforce_member=True):
        if enforce_member:
            if not await self.is_member(name, agent_id):
                return {"ok": False, "reason": "not a member — join first"}
        else:
            # Membership-bypass path (system/operator messages): the sender is not a
            # member, so guard room existence here instead of relying on the membership
            # check, so we never insert an orphan message into a nonexistent room.
            cur = await self._db.execute(
                "SELECT 1 FROM conversations WHERE id=?", (name,))
            if not await cur.fetchone():
                return {"ok": False, "reason": f"no conversation named '{name}'"}
        async with self._wlock:
            cur = await self._db.execute(
                "INSERT INTO conv_messages(conv_id,from_agent,body,kind,created_at) "
                "VALUES(?,?,?,?,?)", (name, agent_id, body, kind, _now()))
            mid = cur.lastrowid
            await self._db.commit()
        if self.on_message:
            try:
                res = self.on_message(name, agent_id, mid)
                if hasattr(res, "__await__"):
                    await res
            except Exception:  # noqa: BLE001, S110 - nudge is best-effort
                pass
        return {"ok": True, "id": mid}

    async def next_agent_seq(self, box, slug):
        async with self._wlock:
            await self._db.execute(
                "INSERT INTO agent_seq(box,name,n) VALUES(?,?,1) "
                "ON CONFLICT(box,name) DO UPDATE SET n=n+1", (box, slug))
            cur = await self._db.execute(
                "SELECT n FROM agent_seq WHERE box=? AND name=?", (box, slug))
            await self._db.commit()
            return (await cur.fetchone())["n"]

    async def mint_agent_token(self, box, label=None):
        token = new_token()
        async with self._wlock:
            await self._db.execute(
                "INSERT INTO agent_tokens(token,box,label,created_at) VALUES(?,?,?,?)",
                (token, box, label, _now()))
            await self._db.commit()
        return token

    async def box_for_token(self, token):
        if not token:
            return None
        cur = await self._db.execute(
            "SELECT box FROM agent_tokens WHERE token=?", (token,))
        r = await cur.fetchone()
        return r["box"] if r else None

    async def box_has_token(self, box):
        cur = await self._db.execute(
            "SELECT 1 FROM agent_tokens WHERE box=? LIMIT 1", (box,))
        return (await cur.fetchone()) is not None

    async def _collect(self, agent_id, room, box, advance, box_view, limit=None,
                       only_new=False, exclude=None, newest_first=False):
        # A blank room is an all-rooms sweep, never a literal conv_id="" (which would
        # match nothing and silently return empty while rooms still have unread).
        room = room or None
        await self._seed_if_new(agent_id)   # a reboot-fresh badge inherits its rooms first
        pred, _extra = self_filter(agent_id, box, "from_agent", ":agent", ":box",
                                   box_view=box_view)
        # `exclude` (drop-box/muted rooms) applies ONLY to the all-rooms sweep; naming a
        # room always reads it. A bulk catch-up thus skips chatty drop-boxes instead of
        # burying the live room under their weeks-old backlog.
        eff_exclude = exclude if (exclude and room is None) else frozenset()
        # Per-room cap: drain the OLDEST `limit` unread, leave the rest (cursor only
        # advances to the last RETURNED message), and tag the room with "more": N so a
        # busy backlog can't blow past the MCP output cap. limit<=0/None => no cap.
        cap = limit if (limit and limit > 0) else None
        fetch_lim = (cap + 1) if cap else -1   # SQLite: a negative LIMIT means no limit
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
        # "what neither the hook nor a prior poll has already given me". This is the view
        # a hook-driven session wants so a backlog the Stop-hook already delivered is not
        # re-served; the DEFAULT stays last_read_id so the no-theft invariant is intact.
        if box_view:
            cursor_col = "delivery_read_id"
        elif only_new:
            cursor_col = "max(last_read_id, delivery_read_id)"
        else:
            cursor_col = "last_read_id"
        out = []
        async with self._wlock:
            cur = await self._db.execute(
                f"SELECT conv_id,{cursor_col} AS cursor FROM conv_members "
                "WHERE agent_id=? AND (? IS NULL OR conv_id=?) ORDER BY conv_id",
                (agent_id, room, room))
            members = await cur.fetchall()
            for m in members:
                if m["conv_id"] in eff_exclude:
                    continue
                if box_view:
                    # Hook delivery is bounded and one-shot: show at most `dcap` of the
                    # NEWEST unread and catch the delivery cursor up to the room HEAD, so a
                    # backlog floods a turn at most once (never the whole history, never
                    # drained over many turns). Skipped messages stay readable via the
                    # interactive poll (last_read_id is untouched here). dcap is always set
                    # (default 10) so the hook can never dump an unbounded backlog.
                    dcap = cap or 10
                    args = {"conv": m["conv_id"], "last": m["cursor"],
                            "agent": agent_id, "box": box}
                    nc = await self._db.execute(
                        "SELECT id,from_agent,body,created_at FROM conv_messages "
                        f"WHERE conv_id=:conv AND id>:last AND {pred} ORDER BY id DESC LIMIT :lim",
                        {**args, "lim": dcap})
                    nrows = await nc.fetchall()
                    if not nrows:
                        continue
                    tc = await self._db.execute(
                        f"SELECT count(*) AS n FROM conv_messages "
                        f"WHERE conv_id=:conv AND id>:last AND {pred}", args)
                    total = int((await tc.fetchone())["n"])
                    nrows = list(reversed(nrows))   # newest `dcap`, chronological order
                    bmore = max(0, total - len(nrows))
                    if advance:
                        hc = await self._db.execute(
                            "SELECT COALESCE(MAX(id),0) AS h FROM conv_messages WHERE conv_id=?",
                            (m["conv_id"],))
                        head = (await hc.fetchone())["h"]
                        await self._db.execute(
                            "UPDATE conv_members SET delivery_read_id=? "
                            "WHERE conv_id=? AND agent_id=?", (head, m["conv_id"], agent_id))
                    entry = {"conv": m["conv_id"], "messages": [
                        {"from": r["from_agent"], "body": r["body"], "at": r["created_at"]}
                        for r in nrows]}
                    if bmore:
                        entry["more"] = bmore
                    out.append(entry)
                    continue
                if newest_first:
                    # Catch-up-to-now (interactive opt-in): return the NEWEST `cap`
                    # unread (chronological) and jump the read cursor to the room HEAD,
                    # so "catch me up" lands at the present instead of paging up through
                    # weeks of oldest-first backlog. Older unread passed over are reported
                    # as "skipped": N (marked read, not retrievable by a later poll — the
                    # deliberate cost of jumping to now). cap None (limit=0) => no cap, so
                    # newest == all and nothing is skipped.
                    args = {"conv": m["conv_id"], "last": m["cursor"],
                            "agent": agent_id, "box": box}
                    nc = await self._db.execute(
                        "SELECT id,from_agent,body,created_at FROM conv_messages "
                        f"WHERE conv_id=:conv AND id>:last AND {pred} ORDER BY id DESC LIMIT :lim",
                        {**args, "lim": cap if cap else -1})
                    nrows = await nc.fetchall()
                    if not nrows:
                        continue
                    nrows = list(reversed(nrows))   # newest `cap`, chronological order
                    skipped = 0
                    if cap:
                        tc = await self._db.execute(
                            f"SELECT count(*) AS n FROM conv_messages "
                            f"WHERE conv_id=:conv AND id>:last AND {pred}", args)
                        total = int((await tc.fetchone())["n"])
                        skipped = max(0, total - len(nrows))
                    if advance:
                        hc = await self._db.execute(
                            "SELECT COALESCE(MAX(id),0) AS h FROM conv_messages WHERE conv_id=?",
                            (m["conv_id"],))
                        head = (await hc.fetchone())["h"]
                        if agent_id == box:
                            await self._db.execute(
                                "UPDATE conv_members SET last_read_id=? "
                                "WHERE conv_id=? AND agent_id=?", (head, m["conv_id"], agent_id))
                        else:
                            await self._db.execute(
                                "UPDATE conv_members SET last_read_id=?, "
                                "delivery_read_id=max(delivery_read_id,?) "
                                "WHERE conv_id=? AND agent_id=?",
                                (head, head, m["conv_id"], agent_id))
                    entry = {"conv": m["conv_id"], "messages": [
                        {"from": r["from_agent"], "body": r["body"], "at": r["created_at"]}
                        for r in nrows]}
                    if skipped:
                        entry["skipped"] = skipped
                    out.append(entry)
                    continue
                q = ("SELECT id,from_agent,body,created_at FROM conv_messages "
                     f"WHERE conv_id=:conv AND id>:last AND {pred} ORDER BY id LIMIT :lim")
                mc = await self._db.execute(q, {"conv": m["conv_id"], "last": m["cursor"],
                                                "agent": agent_id, "box": box, "lim": fetch_lim})
                rows = await mc.fetchall()
                if not rows:
                    continue
                more = 0
                if cap and len(rows) > cap:
                    rows = rows[:cap]
                    mc2 = await self._db.execute(
                        f"SELECT count(*) AS n FROM conv_messages "
                        f"WHERE conv_id=:conv AND id>:last AND {pred}",
                        {"conv": m["conv_id"], "last": rows[-1]["id"],
                         "agent": agent_id, "box": box})
                    more = int((await mc2.fetchone())["n"])
                if advance:
                    if box_view:
                        await self._db.execute(
                            "UPDATE conv_members SET delivery_read_id=? "
                            "WHERE conv_id=? AND agent_id=?",
                            (rows[-1]["id"], m["conv_id"], agent_id))
                    elif agent_id == box:
                        # Bare-box catch-all: its row is shared with a handle-less MCP
                        # session, so the two cursors stay fully independent (interactive
                        # never touches the delivery cursor).
                        await self._db.execute(
                            "UPDATE conv_members SET last_read_id=? "
                            "WHERE conv_id=? AND agent_id=?",
                            (rows[-1]["id"], m["conv_id"], agent_id))
                    else:
                        # Per-session handle: couple asymmetrically — an explicit read
                        # also advances the delivery cursor so the Stop-hook won't
                        # re-notify what was just read (no echo/answer-loop).
                        await self._db.execute(
                            "UPDATE conv_members SET last_read_id=?, "
                            "delivery_read_id=max(delivery_read_id,?) "
                            "WHERE conv_id=? AND agent_id=?",
                            (rows[-1]["id"], rows[-1]["id"], m["conv_id"], agent_id))
                entry = {"conv": m["conv_id"], "messages": [
                    {"from": r["from_agent"], "body": r["body"], "at": r["created_at"]}
                    for r in rows]}
                if more:
                    entry["more"] = more
                out.append(entry)
            if advance:
                await self._db.commit()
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
        cur = await self._db.execute(
            "SELECT id,body,created_at FROM conv_messages "
            "WHERE conv_id=? AND from_agent=? ORDER BY id DESC LIMIT ?",
            (room, agent_id, lim))
        rows = await cur.fetchall()
        mc = await self._db.execute(
            "SELECT agent_id, max(last_read_id, delivery_read_id) AS cur "
            "FROM conv_members WHERE conv_id=? AND agent_id<>?", (room, agent_id))
        others = [(m["agent_id"], m["cur"]) for m in await mc.fetchall()]
        return [{"id": r["id"], "body": r["body"], "at": r["created_at"],
                 "received_by": [a for a, cur in others if cur >= r["id"]],
                 "pending": [a for a, cur in others if cur < r["id"]]}
                for r in rows]

    async def list_rooms(self, agent_id, box=None):
        await self._seed_if_new(agent_id)
        pred, _extra = self_filter(agent_id, box, "x.from_agent", ":agent", ":box")
        q = ("SELECT m.conv_id AS conv, "
             "(SELECT count(*) FROM conv_messages x WHERE x.conv_id=m.conv_id "
             f" AND x.id>m.last_read_id AND {pred}) AS unread "
             "FROM conv_members m WHERE m.agent_id=:agent ORDER BY m.conv_id")
        cur = await self._db.execute(q, {"agent": agent_id, "box": box})
        return [{"conv": r["conv"], "unread": int(r["unread"])} for r in await cur.fetchall()]

    async def all_rooms(self):
        q = ("SELECT cm.conv_id AS conv, count(*) AS members, "
             "(SELECT count(*) FROM conv_messages x WHERE x.conv_id=cm.conv_id) AS messages, "
             "co.title AS title "
             "FROM conv_members cm LEFT JOIN conversations co ON co.id=cm.conv_id "
             "GROUP BY cm.conv_id, co.title ORDER BY cm.conv_id")
        cur = await self._db.execute(q)
        return [{"conv": r["conv"], "members": int(r["members"]),
                 "messages": int(r["messages"]), "title": r["title"]}
                for r in await cur.fetchall()]

    async def box_rooms(self, box):
        cur = await self._db.execute(
            "SELECT DISTINCT conv_id FROM conv_members "
            "WHERE agent_id=? OR agent_id LIKE ? || '-%' ORDER BY conv_id", (box, box))
        return [r["conv_id"] for r in await cur.fetchall()]

    async def checkin(self, box, real_id_req, name, job_description, pane_id,
                      resume=False, legacy_handle=None):
        """See PostgresStore.checkin — claim/negotiate real_id, start lease, badge, mirror
        name+job, optional legacy_handle seeding, return handle + rooms."""
        now = _now()
        exp = _iso_in(_lease_ttl())
        base = real_id_req
        async with self._wlock:
            effective = None
            for cand in [base] + [f"{base}-{i}" for i in range(2, 50)]:
                cur = await self._db.execute(
                    "SELECT lease_pane, lease_expires FROM agents WHERE real_id=?", (cand,))
                row = await cur.fetchone()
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
            sc = await self._db.execute(
                "SELECT n FROM agent_seq WHERE box=? AND name=?", (box, effective))
            sr = await sc.fetchone()
            cur_n = int(sr["n"]) if sr else 0
            mc = await self._db.execute(
                "SELECT MAX(CAST(substr(agent_id, instr(agent_id,'#')+1) AS INTEGER)) AS mb "
                "FROM conv_members WHERE instr(agent_id,'#')>0 AND "
                "substr(agent_id||'#',1,instr(agent_id||'#','#')-1)=?", (effective,))
            mr = await mc.fetchone()
            mb_members = int(mr["mb"]) if mr and mr["mb"] is not None else 0
            badge = max(cur_n, mb_members) + 1
            await self._db.execute(
                "INSERT INTO agent_seq(box,name,n) VALUES(?,?,?) "
                "ON CONFLICT(box,name) DO UPDATE SET n=excluded.n", (box, effective, badge))
            handle = f"{effective}#{badge}"
            if legacy_handle:
                hc = await self._db.execute(
                    "SELECT 1 FROM conv_members WHERE "
                    "substr(agent_id||'#',1,instr(agent_id||'#','#')-1)=? LIMIT 1", (effective,))
                if not await hc.fetchone():
                    await self._db.execute(
                        "INSERT OR IGNORE INTO conv_members "
                        "(conv_id, agent_id, joined_at, last_read_id, delivery_read_id) "
                        "SELECT conv_id, ?, ?, MAX(last_read_id), MAX(delivery_read_id) "
                        "FROM conv_members WHERE "
                        "substr(agent_id||'#',1,instr(agent_id||'#','#')-1)=? GROUP BY conv_id",
                        (handle, now, real_id(legacy_handle)))
            # Seed the fresh badge from its siblings NOW (eagerly), not lazily on first
            # contact, so the returned rooms list and /box/rooms are correct immediately.
            # The badge is above every existing one, so this handle has no rows yet;
            # INSERT OR IGNORE + MAX(cursor) per room mirror _seed_if_new exactly.
            await self._db.execute(
                "INSERT OR IGNORE INTO conv_members "
                "(conv_id, agent_id, joined_at, last_read_id, delivery_read_id) "
                "SELECT conv_id, ?, ?, MAX(last_read_id), MAX(delivery_read_id) "
                "FROM conv_members WHERE agent_id <> ? AND "
                "substr(agent_id||'#',1,instr(agent_id||'#','#')-1)=? GROUP BY conv_id",
                (handle, now, handle, effective))
            self._seeded.add(handle)
            await self._db.execute(
                "INSERT INTO agents (real_id, box, name, job_description, lease_pane, "
                "lease_expires, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(real_id) DO UPDATE SET name=excluded.name, "
                "job_description=excluded.job_description, lease_pane=excluded.lease_pane, "
                "lease_expires=excluded.lease_expires, last_seen=excluded.last_seen",
                (effective, box, name, job_description, pane_id, exp, now, now))
            rc = await self._db.execute(
                "SELECT m.conv_id AS conv, (SELECT count(*) FROM conv_messages x "
                "WHERE x.conv_id=m.conv_id AND x.id>m.last_read_id AND x.from_agent<>m.agent_id) "
                "AS unread FROM conv_members m WHERE m.agent_id=? ORDER BY m.conv_id", (handle,))
            rooms = [{"conv": r["conv"], "unread": int(r["unread"])} for r in await rc.fetchall()]
            await self._db.commit()
        return {"handle": handle, "real_id": effective, "badge": int(badge),
                "negotiated": negotiated, "lease_expires": exp, "rooms": rooms}

    async def heartbeat(self, box, real_id_req, pane_id):
        now = _now()
        exp = _iso_in(_lease_ttl())
        async with self._wlock:
            cur = await self._db.execute(
                "SELECT lease_pane, lease_expires FROM agents WHERE real_id=?", (real_id_req,))
            row = await cur.fetchone()
            if not row:
                return {"ok": False, "reason": "no such agent; checkin first"}
            live = bool(row["lease_expires"] and row["lease_expires"] > now)
            if live and row["lease_pane"] != pane_id:
                return {"ok": False, "reason": "lease held by another pane; re-checkin"}
            await self._db.execute(
                "UPDATE agents SET lease_pane=?, lease_expires=?, last_seen=? WHERE real_id=?",
                (pane_id, exp, now, real_id_req))
            await self._db.commit()
        return {"ok": True, "lease_expires": exp}

    async def release(self, box, real_id_req, pane_id):
        now = _now()
        async with self._wlock:
            cur = await self._db.execute(
                "SELECT lease_pane FROM agents WHERE real_id=?", (real_id_req,))
            row = await cur.fetchone()
            if row and row["lease_pane"] == pane_id:
                await self._db.execute(
                    "UPDATE agents SET lease_expires=?, lease_pane=NULL WHERE real_id=?",
                    (now, real_id_req))
                await self._db.commit()
                return {"ok": True}
        return {"ok": False, "reason": "not the lease holder"}

    async def set_agent_meta(self, box, real_id_req, name, job_description):
        now = _now()
        async with self._wlock:
            await self._db.execute(
                "INSERT INTO agents (real_id, box, name, job_description, first_seen, last_seen) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(real_id) DO UPDATE SET name=excluded.name, "
                "job_description=excluded.job_description, last_seen=excluded.last_seen",
                (real_id_req, box, name, job_description, now, now))
            await self._db.commit()
        return {"ok": True}

    async def get_agent_meta(self, real_id_req):
        now = _now()
        cur = await self._db.execute(
            "SELECT real_id, box, name, job_description, lease_expires, last_seen "
            "FROM agents WHERE real_id=?", (real_id_req,))
        row = await cur.fetchone()
        if not row:
            return None
        return {"real_id": row["real_id"], "box": row["box"], "name": row["name"],
                "job_description": row["job_description"], "lease_expires": row["lease_expires"],
                "last_seen": row["last_seen"],
                "live": bool(row["lease_expires"] and row["lease_expires"] > now)}

    async def box_room_unread(self, box):
        """Every handle of a box ('<box>' or '<box>-*') with its rooms + unread, one
        READ-ONLY query (no writes), for the batched /box/rooms poll. Same self-exclusion
        as list_rooms; does NOT trigger inherit-on-first-contact seeding."""
        cur = await self._db.execute(
            "SELECT m.agent_id AS agent_id, m.conv_id AS conv, "
            "(SELECT count(*) FROM conv_messages x WHERE x.conv_id=m.conv_id "
            " AND x.id>m.last_read_id AND x.from_agent<>m.agent_id) AS unread "
            "FROM conv_members m WHERE m.agent_id=? OR m.agent_id LIKE ? || '-%' "
            "ORDER BY m.agent_id, m.conv_id", (box, box))
        return [{"agent_id": r["agent_id"], "conv": r["conv"], "unread": int(r["unread"])}
                for r in await cur.fetchall()]
