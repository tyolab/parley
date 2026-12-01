import pytest

from parley.stores.sqlite import SqliteStore


@pytest.fixture
async def store():
    s = await SqliteStore.connect(":memory:")
    yield s
    await s.close()


async def test_delivery_poll_does_not_move_interactive_cursor(store):
    await store.create_room("r", "work3")
    await store.join("r", "work3-agent#1")
    await store.join("r", "elitebook2")
    await store.say("r", "work3-agent#1", "same-box session msg")
    await store.say("r", "elitebook2", "other-box msg")
    d = await store.poll("work3", box="work3", box_view=True)
    assert [m["body"] for o in d for m in o["messages"]] == ["other-box msg"]
    i = await store.poll("work3", box="work3", box_view=False)
    assert sorted(m["body"] for o in i for m in o["messages"]) == \
        ["other-box msg", "same-box session msg"]

async def test_session_handle_delivery_no_theft_no_echo(store):
    # A per-session handle (agent_id != box) now has an independent delivery cursor,
    # coupled ASYMMETRICALLY so the Stop-hook (/deliver=box_view) and the agent's own
    # interactive poll never starve each other, yet the hook still never echoes a
    # message the session already read:
    #   - hook delivery advances ONLY delivery_read_id -> it can't consume a peer
    #     message out from under the interactive poll (the reach-apple stall).
    #   - interactive poll advances BOTH cursors -> the hook won't re-notify a
    #     message the session already read explicitly (the engage-mode echo/loop).
    await store.create_room("r", "work3-agent#1")
    await store.join("r", "work3-agent#2")
    await store.say("r", "work3-agent#2", "m1")
    # deliver (box_view=True) as the session handle surfaces m1 via the hook...
    d = await store.poll("work3-agent#1", box="work3", box_view=True)
    assert [m["body"] for o in d for m in o["messages"]] == ["m1"]
    # ...and the interactive poll STILL sees m1 (no theft): the hook only touched
    # the delivery cursor, not the read cursor the agent's poll_convs depends on.
    i = await store.poll("work3-agent#1", box="work3", box_view=False)
    assert [m["body"] for o in i for m in o["messages"]] == ["m1"]
    # that interactive read advanced both cursors, so the hook won't re-notify m1.
    assert await store.poll("work3-agent#1", box="work3", box_view=True) == []
    # reverse direction: interactive read of a new message then delivery must dedupe.
    await store.say("r", "work3-agent#2", "m2")
    i2 = await store.poll("work3-agent#1", box="work3", box_view=False)
    assert [m["body"] for o in i2 for m in o["messages"]] == ["m2"]
    assert await store.poll("work3-agent#1", box="work3", box_view=True) == []


async def test_hook_delivery_does_not_starve_interactive_poll(store):
    # Regression for the reach-apple live stall: two handled peers on different boxes,
    # each with the box-wide engage Stop-hook installed. The hook (box_view=True)
    # firing on every turn must NOT consume the peer message the agent reads via its
    # own interactive poll_convs — otherwise both sides poll and see nothing and the
    # conversation deadlocks even though delivery "happened".
    await store.create_room("reach-apple", "devmac-reach-mac")
    await store.join("reach-apple", "work3-agent-reach#4")
    await store.say("reach-apple", "work3-agent-reach#4", "hello from work3")
    # devmac's Stop-hook fires first and delivers the message...
    h = await store.poll("devmac-reach-mac", box="devmac", box_view=True)
    assert [m["body"] for o in h for m in o["messages"]] == ["hello from work3"]
    # ...devmac's agent then explicitly polls and STILL receives it (was: empty).
    p = await store.poll("devmac-reach-mac", box="devmac", box_view=False)
    assert [m["body"] for o in p for m in o["messages"]] == ["hello from work3"]


async def test_only_new_skips_hook_delivered_backlog_and_dedupes(store):
    # A hook-driven session: the Stop-hook (box_view) delivers a backlog, then the
    # session catches up with poll(only_new=True), which must NOT re-serve what the hook
    # already gave it (reads past the delivery cursor too) — unlike the DEFAULT poll,
    # which still returns everything (the no-theft invariant, covered above).
    await store.create_room("r", "work3-agent#1")
    await store.join("r", "work3-agent#2")
    await store.say("r", "work3-agent#2", "m1")
    await store.say("r", "work3-agent#2", "m2")
    d = await store.poll("work3-agent#1", box="work3", box_view=True)  # hook delivers
    assert [m["body"] for o in d for m in o["messages"]] == ["m1", "m2"]
    # only_new: the hook already delivered m1,m2 -> nothing new to catch up on
    assert await store.poll("work3-agent#1", box="work3", box_view=False,
                            only_new=True) == []
    # a genuinely new message -> only_new returns just it, and advances BOTH cursors
    await store.say("r", "work3-agent#2", "m3")
    i = await store.poll("work3-agent#1", box="work3", box_view=False, only_new=True)
    assert [m["body"] for o in i for m in o["messages"]] == ["m3"]
    # so the hook won't re-deliver m3 either (only_new advanced the delivery cursor)
    assert await store.poll("work3-agent#1", box="work3", box_view=True) == []


async def test_default_poll_still_reserves_hook_delivered_no_theft(store):
    # Guard: the DEFAULT (only_new=False) is unchanged — after the hook delivers m1,
    # the interactive poll STILL returns it. only_new must be strictly opt-in.
    await store.create_room("r", "work3-agent#1")
    await store.join("r", "work3-agent#2")
    await store.say("r", "work3-agent#2", "m1")
    assert len(await store.poll("work3-agent#1", box="work3", box_view=True)) == 1
    i = await store.poll("work3-agent#1", box="work3", box_view=False)  # default
    assert [m["body"] for o in i for m in o["messages"]] == ["m1"]


async def test_join_starts_delivery_cursor_at_head_no_hook_flood(store):
    # A room with history that predates the join: the Stop hook (box_view) must NOT push
    # the backlog at the joiner (delivery cursor starts at the room head), while a
    # deliberate interactive poll still catches up (interactive cursor starts at 0).
    await store.create_room("r", "alice")
    for i in range(5):
        await store.say("r", "alice", f"old{i}")
    await store.join("r", "bob")  # joins AFTER the 5 messages
    assert await store.poll("bob", box=None, box_view=True) == []   # hook: nothing pushed
    out = await store.poll("bob", box=None)                          # interactive: full backlog
    assert [m["body"] for o in out for m in o["messages"]] == \
        ["old0", "old1", "old2", "old3", "old4"]
    await store.say("r", "alice", "new")                            # a message AFTER join
    d = await store.poll("bob", box=None, box_view=True)
    assert [m["body"] for o in d for m in o["messages"]] == ["new"]  # that one is delivered


async def test_hook_delivery_is_capped_and_one_shot(store):
    # A flood (more unread than the cap): box_view returns the NEWEST `cap` (chronological),
    # marks the rest with "more", and advances the delivery cursor to the room head so it is
    # ONE-SHOT — the next hook poll returns nothing, not the drained remainder. The skipped
    # messages remain readable via the interactive poll.
    await store.create_room("r", "alice")
    await store.join("r", "bob")  # joins empty
    for i in range(25):
        await store.say("r", "alice", f"m{i}")
    d = await store.poll("bob", box=None, box_view=True, limit=3)
    assert [m["body"] for o in d for m in o["messages"]] == ["m22", "m23", "m24"]
    assert d[0]["more"] == 22
    assert await store.poll("bob", box=None, box_view=True, limit=3) == []   # one-shot
    i = await store.poll("bob", box=None, limit=0)                            # still pollable
    assert len([m for o in i for m in o["messages"]]) == 25


async def test_bare_box_catchall_cursor_is_independent(store):
    # The bare-box catch-all (agent_id == box) keeps a delivery cursor independent
    # from the interactive cursor: it can share a conv_members row with a
    # handle-less MCP session, so the two paths must not consume each other.
    await store.create_room("r", "work3")
    await store.join("r", "elitebook2")
    await store.say("r", "elitebook2", "m1")
    assert len(await store.poll("work3", box="work3", box_view=True)) == 1
    assert await store.poll("work3", box="work3", box_view=True) == []
    # the interactive cursor was untouched by the delivery poll above
    assert len(await store.poll("work3", box="work3", box_view=False)) == 1
    assert await store.poll("work3", box="work3", box_view=False) == []


async def test_newest_first_jumps_to_now_and_is_one_shot(store):
    # Catch-up-to-now: newest_first returns the NEWEST `limit` unread (chronological),
    # reports the older ones as "skipped", and jumps the interactive cursor to the room
    # head so a second poll returns nothing (no paging up through weeks of oldest-first
    # backlog). Contrast test_hook_delivery_is_capped_and_one_shot, which is the hook path.
    await store.create_room("r", "alice")
    await store.join("r", "bob")
    for i in range(25):
        await store.say("r", "alice", f"m{i}")
    out = await store.poll("bob", box=None, limit=3, newest_first=True)
    assert [m["body"] for o in out for m in o["messages"]] == ["m22", "m23", "m24"]
    assert out[0]["skipped"] == 22
    # cursor jumped to head: the 22 older ones are now read, not re-served
    assert await store.poll("bob", box=None, limit=3, newest_first=True) == []
    assert await store.poll("bob", box=None, limit=0) == []


async def test_newest_first_no_cap_returns_all_without_skipped(store):
    # limit=0 => no cap, so newest == all and nothing is skipped (still chronological).
    await store.create_room("r", "alice")
    await store.join("r", "bob")
    for i in range(4):
        await store.say("r", "alice", f"m{i}")
    out = await store.poll("bob", box=None, limit=0, newest_first=True)
    assert [m["body"] for o in out for m in o["messages"]] == ["m0", "m1", "m2", "m3"]
    assert "skipped" not in out[0]


async def test_peek_newest_first_does_not_advance_cursor(store):
    # peek is read-only: newest_first shows the recent end but marks nothing read, so a
    # later default poll still returns the whole backlog.
    await store.create_room("r", "alice")
    await store.join("r", "bob")
    for i in range(10):
        await store.say("r", "alice", f"m{i}")
    p = await store.peek("bob", box=None, limit=2, newest_first=True)
    assert [m["body"] for o in p for m in o["messages"]] == ["m8", "m9"]
    assert p[0]["skipped"] == 8
    # nothing consumed: the default oldest-first poll still has all 10
    full = await store.poll("bob", box=None, limit=0)
    assert len([m for o in full for m in o["messages"]]) == 10


async def test_muted_room_skipped_on_sweep_but_read_when_named(store):
    # A drop-box in `exclude` is skipped on the all-rooms sweep (conv=None) so its backlog
    # can't bury the live room — but naming it explicitly still reads it in full, and the
    # exclusion never touches a different room.
    await store.create_room("parley-feedback", "alice")
    await store.create_room("tio", "alice")
    await store.join("parley-feedback", "bob")
    await store.join("tio", "bob")
    await store.say("parley-feedback", "alice", "old drop-box chatter")
    await store.say("tio", "alice", "live message")
    mute = {"parley-feedback"}
    # sweep: only the live room, drop-box skipped
    sweep = await store.peek("bob", box=None, exclude=mute)
    assert [o["conv"] for o in sweep] == ["tio"]
    # naming the muted room reads it regardless of exclude
    named = await store.peek("bob", "parley-feedback", exclude=mute)
    assert [m["body"] for o in named for m in o["messages"]] == ["old drop-box chatter"]
    # a sweep with no mute set still sees both (exclusion is opt-in)
    both = await store.peek("bob", box=None)
    assert sorted(o["conv"] for o in both) == ["parley-feedback", "tio"]


async def test_muted_sweep_does_not_advance_skipped_room_cursor(store):
    # A muting poll (advance=True) must not consume the muted room: its cursor is
    # untouched, so naming it afterwards still returns its backlog.
    await store.create_room("parley-feedback", "alice")
    await store.join("parley-feedback", "bob")
    await store.say("parley-feedback", "alice", "m1")
    assert await store.poll("bob", box=None, exclude={"parley-feedback"}) == []
    named = await store.poll("bob", "parley-feedback")
    assert [m["body"] for o in named for m in o["messages"]] == ["m1"]


async def test_recent_annotates_per_recipient_delivery(store):
    # A sender can SEE who has/hasn't received each of their messages, so a committed-but-
    # undelivered send is caught at a glance instead of days later. "received" = either
    # cursor at/past the id (hook-delivered OR explicitly read); "pending" = not yet.
    await store.create_room("r", "alice")
    await store.join("r", "bob")
    await store.join("r", "carol")
    await store.say("r", "alice", "handoff")
    rec = await store.recent("alice", "r", 5)
    assert rec[0]["received_by"] == [] and sorted(rec[0]["pending"]) == ["bob", "carol"]
    # bob reads it interactively -> received; carol still pending (the hilia failure shape)
    await store.poll("bob", box=None)
    rec = await store.recent("alice", "r", 5)
    assert rec[0]["received_by"] == ["bob"] and rec[0]["pending"] == ["carol"]
    # carol gets it via the Stop-hook (box_view delivery) -> received too, pending empties
    await store.poll("carol", box=None, box_view=True)
    rec = await store.recent("alice", "r", 5)
    assert sorted(rec[0]["received_by"]) == ["bob", "carol"] and rec[0]["pending"] == []


async def test_blank_room_is_all_rooms_sweep(store):
    # A blank room ("") must behave like a no-arg all-rooms sweep, NOT a literal conv_id=""
    # (which matches nothing and silently returns [] while rooms still have unread). This
    # is the store-backend#5 regression: a /catchup whose client sent conv="" got {} and
    # missed direct messages; list_convs still showed them and a per-room poll returned them.
    await store.create_room("a", "alice"); await store.join("a", "bob")
    await store.create_room("b", "alice"); await store.join("b", "bob")
    await store.say("a", "alice", "m-a"); await store.say("b", "alice", "m-b")
    assert sorted(o["conv"] for o in await store.peek("bob", room="", box=None)) == ["a", "b"]
    assert sorted(o["conv"] for o in
                  await store.peek("bob", room="", box=None, newest_first=True)) == ["a", "b"]


async def test_reboot_badge_inherits_sibling_rooms_and_cursor(store):
    # The reboot bug: a box restarts, the session gets a NEW badge (#7), which under
    # full-handle membership was a stranger to every room #6 joined -> "not a member" +
    # full-history replay. Inherit-on-first-contact: #7 keeps #6's rooms AND read position.
    await store.create_room("hilia", "alice")
    await store.join("hilia", "work3-agent-reach#6")
    for i in range(3):
        await store.say("hilia", "alice", f"m{i}")
    got = await store.poll("work3-agent-reach#6", box="work3")   # #6 reads m0,m1,m2
    assert [m["body"] for o in got for m in o["messages"]] == ["m0", "m1", "m2"]
    await store.say("hilia", "alice", "m3")                      # arrives after #6's read
    # reboot -> fresh badge #7, never joined anything:
    assert await store.is_member("hilia", "work3-agent-reach#7") is True   # inherited, no join
    got7 = await store.poll("work3-agent-reach#7", box="work3")
    assert [m["body"] for o in got7 for m in o["messages"]] == ["m3"]       # no replay of m0..m2


async def test_concurrent_badges_diverge_and_neither_misses(store):
    # Two live badges of the same agent each seed once then keep OWN cursors, so a new
    # message reaches BOTH (no shared mailbox, no sibling starving the other).
    await store.create_room("r", "alice")
    await store.join("r", "work3-agent-reach#6")
    await store.say("r", "alice", "old")
    await store.poll("work3-agent-reach#6", box="work3")          # #6 reads "old"
    await store.is_member("r", "work3-agent-reach#7")             # #7 seeds from #6 (cursor=old)
    await store.say("r", "alice", "new")
    a = await store.poll("work3-agent-reach#6", box="work3")
    b = await store.poll("work3-agent-reach#7", box="work3")
    assert [m["body"] for o in a for m in o["messages"]] == ["new"]
    assert [m["body"] for o in b for m in o["messages"]] == ["new"]   # sibling didn't eat it


async def test_distinct_name_inherits_nothing(store):
    # A genuinely different agent name has no sibling, so it inherits nothing and is not
    # silently auto-joined (seeding is scoped to the same real_id).
    await store.create_room("r", "alice")
    await store.join("r", "work3-agent-reach#1")
    await store.say("r", "alice", "hi")
    assert await store.is_member("r", "work3-agent-other#1") is False
    assert await store.poll("work3-agent-other#1", box="work3") == []


async def test_connect_migrates_old_db_missing_delivery_column(tmp_path):
    # A DB created before the delivery cursor (no delivery_read_id) must be migrated
    # by connect(), not crash on the box_view delivery path.
    import aiosqlite
    p = str(tmp_path / "old.db")
    db = await aiosqlite.connect(p)
    await db.execute(
        "CREATE TABLE conv_members (conv_id TEXT NOT NULL, agent_id TEXT NOT NULL, "
        "joined_at TEXT NOT NULL, last_read_id INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (conv_id, agent_id))")
    await db.commit()
    await db.close()
    s = await SqliteStore.connect(p)  # must ALTER-add delivery_read_id, not raise
    await s.create_room("r", "a")
    await s.join("r", "b")
    await s.say("r", "b", "hi")
    d = await s.poll("a", box=None, box_view=True)  # delivery path uses delivery_read_id
    assert [m["body"] for o in d for m in o["messages"]] == ["hi"]
    await s.close()
