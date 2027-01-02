"""The Stop-hook /deliver endpoint must not blast the box's room traffic into a
bare-box identity — a pane that could not name its own session. Doing so surfaces
rooms the session never joined (the token-wasting cross-room blast)."""
import httpx

from parley.gateway.app import build_app
from parley.stores.sqlite import SqliteStore
from parley.transports.polling import PollingTransport


async def _client():
    store = await SqliteStore.connect(":memory:")
    app = build_app(store, PollingTransport(), admin_token="adm")
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    tok = await store.mint_agent_token("work3")  # agent token bound to box work3
    return store, c, tok


def _h(tok, agent=None):
    h = {"Authorization": f"Bearer {tok}"}
    if agent is not None:
        h["X-Parley-Agent"] = agent
    return h


async def test_bare_box_deliver_is_empty_even_with_unread_box_rooms():
    store, c, tok = await _client()
    # A concrete session creates a room and the bare box joins it.
    await c.post("/rooms", json={"name": "r"}, headers=_h(tok, "work3-agent-a#1"))
    await c.post("/rooms/r/join", headers=_h(tok, "work3"))          # bare box joins r
    # A peer posts AFTER the bare box joined, so it is genuinely unread for the box.
    await c.post("/rooms/r/messages", json={"body": "hello box"},
                 headers=_h(tok, "work3-agent-a#1"))
    # The Stop hook of an identity-less pane resolves to the bare box. It must get
    # nothing, not the box's room traffic.
    r = await c.get("/deliver", headers=_h(tok, "work3"))
    assert r.json() == {"conversations": []}
    # Same with no X-Parley-Agent header at all (token still resolves to the box).
    r2 = await c.get("/deliver", headers=_h(tok))
    assert r2.json() == {"conversations": []}
    await c.aclose(); await store.close()


async def test_concrete_agent_still_gets_its_own_rooms():
    store, c, tok = await _client()
    await c.post("/rooms", json={"name": "r"}, headers=_h(tok, "work3-agent-a#1"))
    await c.post("/rooms/r/join", headers=_h(tok, "work3-agent-b#1"))
    await c.post("/rooms/r/messages", json={"body": "hi b"},
                 headers=_h(tok, "work3-agent-a#1"))
    r = await c.get("/deliver", headers=_h(tok, "work3-agent-b#1"))
    convs = r.json()["conversations"]
    assert convs and convs[0]["conv"] == "r"
    assert convs[0]["messages"][0]["body"] == "hi b"
    await c.aclose(); await store.close()
