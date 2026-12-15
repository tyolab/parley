import pytest

from parley.stores.sqlite import SqliteStore


@pytest.fixture
async def store():
    s = await SqliteStore.connect(":memory:")
    yield s
    await s.close()


async def test_checkin_claims_badge_lease_and_mirrors_meta(store):
    await store.create_room("r", "work3-agent-other#1")   # unrelated creator, no reach badge yet
    r = await store.checkin("work3", "work3-agent-reach", "Reach", "iOS helper", "pane-1")
    assert r["real_id"] == "work3-agent-reach" and r["negotiated"] is False
    assert r["handle"] == "work3-agent-reach#1" and r["badge"] == 1 and r["lease_expires"]
    m = await store.get_agent_meta("work3-agent-reach")
    assert m["name"] == "Reach" and m["job_description"] == "iOS helper" and m["live"] is True


async def test_checkin_negotiates_on_live_conflict_but_same_pane_reclaims(store):
    a = await store.checkin("work3", "work3-agent-trader", "T", "", "pane-A")
    assert a["real_id"] == "work3-agent-trader"
    b = await store.checkin("work3", "work3-agent-trader", "T2", "", "pane-B")   # live conflict
    assert b["real_id"] == "work3-agent-trader-2" and b["negotiated"] is True
    a2 = await store.checkin("work3", "work3-agent-trader", "T", "", "pane-A")   # my own -> reclaim
    assert a2["real_id"] == "work3-agent-trader" and a2["negotiated"] is False


async def test_checkin_legacy_handle_seeds_a_renamed_agent(store):
    # old handle is in two rooms with a read position; rename -> new real_id inherits them
    await store.create_room("r1", "x"); await store.join("r1", "work3-agent-trader#3")
    await store.create_room("r2", "x"); await store.join("r2", "work3-agent-trader#3")
    await store.say("r1", "x", "m1")
    r = await store.checkin("work3", "work3-agent-trader-fx", "FX", "", "pane-1",
                            legacy_handle="work3-agent-trader#3")
    assert sorted(x["conv"] for x in r["rooms"]) == ["r1", "r2"]
    # membership really copied: the new handle can poll the inherited room's unread
    got = await store.poll(r["handle"], box="work3")
    assert any(m["body"] == "m1" for o in got for m in o["messages"])


async def test_checkin_badge_clears_preexisting_launcher_badges_and_seeds_rooms(store):
    # Launchers already minted badges that live in conv_members with real memberships,
    # but nobody has checked in yet (agent_seq empty, so a naive counter would start at 1).
    # The newest sibling (#7) sits in three rooms; a stale smaller badge (#2) in one.
    for rm in ("a", "b", "c"):
        await store.create_room(rm, "x")
    await store.join("a", "work3-agent-reach#2")          # stale small badge, 1 room
    for rm in ("a", "b", "c"):
        await store.join(rm, "work3-agent-reach#7")        # newest badge, 3 rooms
    # First check-in must mint a badge ABOVE every pre-existing one — never #1/#2, which
    # already carry (stale) membership — so the fresh handle starts clean.
    r = await store.checkin("work3", "work3-agent-reach", "Reach", "", "pane-1")
    assert r["badge"] > 7 and r["handle"] == f"work3-agent-reach#{r['badge']}"
    # ...and it inherits the UNION of its siblings' rooms right away (not []), so the
    # returned rooms list and /box/rooms are correct from the first call.
    assert sorted(x["conv"] for x in r["rooms"]) == ["a", "b", "c"]
    # A second check-in stays monotonic and lands on its own fresh, clean badge.
    r2 = await store.checkin("work3", "work3-agent-reach", "Reach", "", "pane-1")
    assert r2["badge"] > r["badge"]


async def test_heartbeat_reject_other_pane_then_release(store):
    await store.checkin("work3", "work3-agent-x", "X", "", "pane-A")
    assert (await store.heartbeat("work3", "work3-agent-x", "pane-A"))["ok"] is True
    assert (await store.heartbeat("work3", "work3-agent-x", "pane-B"))["ok"] is False  # live, not yours
    assert (await store.release("work3", "work3-agent-x", "pane-A"))["ok"] is True
    assert (await store.heartbeat("work3", "work3-agent-x", "pane-B"))["ok"] is True    # freed


async def test_set_agent_meta_overwrites(store):
    await store.checkin("work3", "work3-agent-y", "Y", "role1", "p1")
    await store.set_agent_meta("work3", "work3-agent-y", "Y2", "role2")
    m = await store.get_agent_meta("work3-agent-y")
    assert m["name"] == "Y2" and m["job_description"] == "role2"
    assert await store.get_agent_meta("work3-agent-nope") is None
