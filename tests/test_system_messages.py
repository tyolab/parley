import httpx
import pytest

from parley.gateway.app import build_app
from parley.stores.sqlite import SqliteStore
from parley.transports.polling import PollingTransport


@pytest.fixture
async def open_client():
    """Open mode (no admin token): every caller is admin, so kind=system is allowed."""
    store = await SqliteStore.connect(":memory:")
    app = build_app(store, PollingTransport())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        c.headers["X-Parley-Agent"] = "alice"
        yield c
    await store.close()


async def _locked():
    store = await SqliteStore.connect(":memory:")
    app = build_app(store, PollingTransport(), admin_token="adm")
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    return store, c


async def test_system_message_delivered_to_members_as_system_sender(open_client):
    c = open_client
    await c.post("/rooms", json={"name": "r"})
    await c.post("/rooms/r/join", headers={"X-Parley-Agent": "bob"})
    # Admin (open mode) posts a system announcement; sender is not a member of r.
    r = await c.post("/rooms/r/messages", json={"body": "@all gateway restart in 5m",
                                                "kind": "system"})
    assert r.status_code == 200 and r.json()["ok"] is True
    # bob receives it, attributed to the reserved 'system' sender.
    poll = await c.get("/poll", headers={"X-Parley-Agent": "bob"})
    msgs = poll.json()["conversations"][0]["messages"]
    assert msgs[0]["body"] == "@all gateway restart in 5m"
    assert msgs[0]["from"] == "system"


async def test_system_message_has_no_lonely_sender_warning(open_client):
    c = open_client
    await c.post("/rooms", json={"name": "r"})
    r = await c.post("/rooms/r/messages", json={"body": "notice", "kind": "system"})
    # Even though 'system' is not a member, no "you are the only member" warning.
    assert "warning" not in r.json()


async def test_system_message_to_nonexistent_room_fails(open_client):
    r = await open_client.post("/rooms/ghost/messages",
                               json={"body": "x", "kind": "system"})
    assert r.json()["ok"] is False and "no conversation" in r.json()["reason"].lower()


async def test_non_admin_cannot_post_system_message():
    store, c = await _locked()
    await c.post("/rooms", json={"name": "r"},
                 headers={"Authorization": "Bearer adm", "X-Parley-Agent": "op"})
    tok = await store.mint_agent_token("work3")  # ordinary agent token, not admin
    r = await c.post("/rooms/r/messages", json={"body": "spoof", "kind": "system"},
                     headers={"Authorization": f"Bearer {tok}",
                              "X-Parley-Agent": "work3-agent#1"})
    assert r.status_code == 403
    await c.aclose(); await store.close()


async def test_admin_can_post_system_message_locked_mode():
    store, c = await _locked()
    await c.post("/rooms", json={"name": "r"},
                 headers={"Authorization": "Bearer adm", "X-Parley-Agent": "op"})
    r = await c.post("/rooms/r/messages", json={"body": "heads up", "kind": "system"},
                     headers={"Authorization": "Bearer adm"})
    assert r.status_code == 200 and r.json()["ok"] is True
    await c.aclose(); await store.close()
