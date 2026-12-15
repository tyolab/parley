import pytest

from tests.pg_util import fresh_store

pytestmark = pytest.mark.asyncio


async def test_rooms_membership_say():
    s = await fresh_store()
    try:
        assert await s.create_room("r", "alice", title="Hi") == {"created": True, "conv": "r"}
        assert await s.create_room("r", "bob") == {"created": False, "conv": "r"}
        assert set(await s.members("r")) == {"alice", "bob"}
        assert await s.join("ghost", "x") == {"joined": False, "exists": False}
        assert (await s.say("r", "stranger", "no"))["ok"] is False
        a = await s.say("r", "alice", "one"); b = await s.say("r", "alice", "two")
        assert a["ok"] and b["id"] > a["id"]
        assert await s.is_member("r", "alice") is True
        await s.leave("r", "bob")
        assert await s.is_member("r", "bob") is False
    finally:
        await s.close()


async def test_tokens_and_seq():
    s = await fresh_store()
    try:
        t1 = await s.mint_agent_token("work3"); t2 = await s.mint_agent_token("work3")
        assert t1 != t2
        assert await s.box_for_token(t1) == "work3"
        assert await s.box_for_token("nope") is None
        assert await s.next_agent_seq("work3", "") == 1
        assert await s.next_agent_seq("work3", "") == 2
        assert await s.box_has_token("work3") is True   # claimed by t1/t2 above
        assert await s.box_has_token("neverseen") is False
    finally:
        await s.close()


async def test_poll_cursor_and_delivery_independence():
    s = await fresh_store()
    try:
        await s.create_room("r", "work3")
        await s.join("r", "work3-agent#1")
        await s.join("r", "elitebook2")
        await s.say("r", "work3-agent#1", "same-box session")
        await s.say("r", "elitebook2", "other box")
        i = await s.poll("work3", box="work3", box_view=False)
        assert sorted(m["body"] for o in i for m in o["messages"]) == \
            ["other box", "same-box session"]
        assert await s.poll("work3", box="work3", box_view=False) == []
        d = await s.poll("work3", box="work3", box_view=True)
        assert [m["body"] for o in d for m in o["messages"]] == ["other box"]
    finally:
        await s.close()


async def test_peek_and_directory():
    s = await fresh_store()
    try:
        await s.create_room("r", "alice", title="Room R")
        await s.join("r", "bob")
        await s.say("r", "alice", "hi")
        assert len((await s.peek("bob"))[0]["messages"]) == 1
        assert len((await s.peek("bob"))[0]["messages"]) == 1
        assert await s.list_rooms("bob", box=None) == [{"conv": "r", "unread": 1}]
        assert await s.all_rooms() == [
            {"conv": "r", "members": 2, "messages": 1, "title": "Room R"}]
        await s.create_room("r2", "work3-agent#9")
        assert set(await s.box_rooms("work3")) == {"r2"}
    finally:
        await s.close()


async def test_say_lock_timeout_fails_cleanly_without_writing():
    # Under same-room contention the per-room advisory lock used to make a say hang
    # until the client timed out, leaving it unknowable whether the row committed.
    # With lock_timeout the acquisition fails FAST and BEFORE the insert, so the send
    # returns a clean retryable error and nothing is written.
    import asyncpg

    from tests.pg_util import DSN
    s = await fresh_store()
    try:
        s._say_lock_timeout_ms = 100
        await s.create_room("r", "alice")
        await s.join("r", "bob")
        # Hold the room's advisory lock from a separate session/txn.
        holder = await asyncpg.connect(DSN)
        tx = holder.transaction()
        await tx.start()
        await holder.execute("SELECT pg_advisory_xact_lock(hashtext($1))", "r")
        try:
            res = await s.say("r", "bob", "contended")
            assert res["ok"] is False and res.get("retry") is True
            assert await s.recent("bob", "r", 10) == []   # nothing written
        finally:
            await tx.rollback()   # release the lock
            await holder.close()
        # once the lock is free, the same send succeeds (and is the only copy).
        assert (await s.say("r", "bob", "contended"))["ok"] is True
        assert [m["body"] for m in await s.recent("bob", "r", 10)] == ["contended"]
    finally:
        await s.close()


async def test_newest_first_jumps_to_now_and_is_one_shot_pg():
    # PG path for the catch-up-to-now view: newest `limit` chronological, "skipped": N,
    # and the interactive cursor jumps to head so a repeat poll returns nothing.
    s = await fresh_store()
    try:
        await s.create_room("r", "alice")
        await s.join("r", "bob")
        for i in range(25):
            await s.say("r", "alice", f"m{i}")
        out = await s.poll("bob", box=None, limit=3, newest_first=True)
        assert [m["body"] for o in out for m in o["messages"]] == ["m22", "m23", "m24"]
        assert out[0]["skipped"] == 22
        assert await s.poll("bob", box=None, limit=3, newest_first=True) == []
        assert await s.poll("bob", box=None, limit=0) == []
        # no cap => all, nothing skipped
        await s.say("r", "alice", "later")
        out2 = await s.poll("bob", box=None, limit=0, newest_first=True)
        assert [m["body"] for o in out2 for m in o["messages"]] == ["later"]
        assert "skipped" not in out2[0]
    finally:
        await s.close()


async def test_muted_room_skipped_on_sweep_but_read_when_named_pg():
    # PG path for drop-box muting: a room in `exclude` is skipped on the all-rooms sweep
    # (and its cursor untouched), but a named read ignores the exclusion.
    s = await fresh_store()
    try:
        await s.create_room("parley-feedback", "alice")
        await s.create_room("tio", "alice")
        await s.join("parley-feedback", "bob")
        await s.join("tio", "bob")
        await s.say("parley-feedback", "alice", "drop-box chatter")
        await s.say("tio", "alice", "live message")
        mute = {"parley-feedback"}
        sweep = await s.poll("bob", box=None, exclude=mute)
        assert [o["conv"] for o in sweep] == ["tio"]
        # muted room's cursor was not advanced by the sweep: still fully readable by name
        named = await s.poll("bob", "parley-feedback", exclude=mute)
        assert [m["body"] for o in named for m in o["messages"]] == ["drop-box chatter"]
    finally:
        await s.close()


async def test_recent_per_recipient_delivery_pg():
    # PG path for the delivery annotation: received_by / pending track each member's
    # furthest cursor, so a sender sees a message that reached nobody.
    s = await fresh_store()
    try:
        await s.create_room("r", "alice")
        await s.join("r", "bob")
        await s.join("r", "carol")
        await s.say("r", "alice", "handoff")
        rec = await s.recent("alice", "r", 5)
        assert rec[0]["received_by"] == [] and sorted(rec[0]["pending"]) == ["bob", "carol"]
        await s.poll("bob", box=None)                       # bob reads -> received
        await s.poll("carol", box=None, box_view=True)      # carol via hook -> received
        rec = await s.recent("alice", "r", 5)
        assert sorted(rec[0]["received_by"]) == ["bob", "carol"] and rec[0]["pending"] == []
    finally:
        await s.close()


async def test_blank_room_is_all_rooms_sweep_pg():
    # PG path: room="" must sweep all rooms, not match conv_id="" and return empty.
    s = await fresh_store()
    try:
        await s.create_room("a", "alice"); await s.join("a", "bob")
        await s.create_room("b", "alice"); await s.join("b", "bob")
        await s.say("a", "alice", "m-a"); await s.say("b", "alice", "m-b")
        assert sorted(o["conv"] for o in await s.peek("bob", room="", box=None)) == ["a", "b"]
        nf = await s.peek("bob", room="", box=None, newest_first=True)
        assert sorted(o["conv"] for o in nf) == ["a", "b"]
    finally:
        await s.close()


async def test_reboot_badge_inherits_rooms_and_cursor_pg():
    # PG path for inherit-on-first-contact: a new session badge keeps its sibling's rooms
    # and furthest read position across a reboot, instead of looking un-joined.
    s = await fresh_store()
    try:
        await s.create_room("hilia", "alice")
        await s.join("hilia", "work3-agent-reach#6")
        for i in range(3):
            await s.say("hilia", "alice", f"m{i}")
        await s.poll("work3-agent-reach#6", box="work3")          # #6 reads m0..m2
        await s.say("hilia", "alice", "m3")
        assert await s.is_member("hilia", "work3-agent-reach#7") is True
        got = await s.poll("work3-agent-reach#7", box="work3")
        assert [m["body"] for o in got for m in o["messages"]] == ["m3"]
        # a fresh badge whose FIRST action is a plain say must inherit membership too
        # (postgres say does its OWN membership check, not via is_member)
        assert (await s.say("hilia", "work3-agent-reach#8", "hi from reboot"))["ok"] is True
        # a distinct name inherits nothing
        assert await s.is_member("hilia", "work3-agent-other#1") is False
        assert (await s.say("hilia", "work3-agent-other#1", "nope"))["ok"] is False
    finally:
        await s.close()


async def test_checkin_badge_clears_preexisting_launcher_badges_and_seeds_rooms_pg():
    s = await fresh_store()
    try:
        # Launcher-minted badges already carry (stale) memberships; agent_seq is empty.
        for rm in ("a", "b", "c"):
            await s.create_room(rm, "x")
        await s.join("a", "work3-agent-reach#2")            # stale small badge, 1 room
        for rm in ("a", "b", "c"):
            await s.join(rm, "work3-agent-reach#7")          # newest badge, 3 rooms
        r = await s.checkin("work3", "work3-agent-reach", "Reach", "", "pane-1")
        assert r["badge"] > 7 and r["handle"] == f"work3-agent-reach#{r['badge']}"
        assert sorted(x["conv"] for x in r["rooms"]) == ["a", "b", "c"]
        r2 = await s.checkin("work3", "work3-agent-reach", "Reach", "", "pane-1")
        assert r2["badge"] > r["badge"]
    finally:
        await s.close()


async def test_checkin_negotiate_and_legacy_seed_pg():
    s = await fresh_store()
    try:
        a = await s.checkin("work3", "work3-agent-trader", "T", "", "pane-A")
        assert a["real_id"] == "work3-agent-trader"
        b = await s.checkin("work3", "work3-agent-trader", "T2", "", "pane-B")
        assert b["real_id"] == "work3-agent-trader-2" and b["negotiated"] is True
        # legacy seeding on rename
        await s.create_room("r1", "x"); await s.join("r1", "work3-agent-trader#3")
        await s.say("r1", "x", "m1")
        r = await s.checkin("work3", "work3-agent-trader-fx", "FX", "", "p1",
                            legacy_handle="work3-agent-trader#3")
        assert [x["conv"] for x in r["rooms"]] == ["r1"]
        got = await s.poll(r["handle"], box="work3")
        assert any(m["body"] == "m1" for o in got for m in o["messages"])
        # heartbeat/release + metadata
        assert (await s.heartbeat("work3", "work3-agent-trader", "pane-A"))["ok"] is True
        assert (await s.heartbeat("work3", "work3-agent-trader", "pane-Z"))["ok"] is False
        m = await s.get_agent_meta("work3-agent-trader")
        assert m["name"] == "T" and m["live"] is True
    finally:
        await s.close()
