"""Runtime switches: one DynamoDB item, read by the gateway every SWITCHES_POLL_S."""
import httpx
import pytest

import fake_llama
from claude_common import switches as SW
from conftest import API_KEY, login, wait_until
from test_gateway import _send


@pytest.fixture
def gw(gateway_factory):
    return gateway_factory(SWITCHES_POLL_S="0.2", V1_AUTH="key,oauth,open")


def flip(aws, **values):
    for name, value in values.items():
        SW.write(aws["store"].t, name, value)


def ready(c):
    return c.get("/ready").json()


def test_parse_and_defaults():
    assert SW.parse("read_only", "TRUE") is True and SW.parse("v1_open", "off") is False
    assert SW.parse("banner", "  hello ") == "hello" and len(SW.parse("banner", "x" * 500)) == SW.BANNER_MAX
    with pytest.raises(ValueError):
        SW.parse("read_only", "maybe")
    with pytest.raises(ValueError):
        SW.parse("nonsense", "true")
    assert SW.merged({"read_only": "yes", "banner": 3, "other": 1}) == SW.DEFAULTS     # wrong types ignored


def test_read_only_blocks_writes_but_not_reads(aws, gw):
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "ro")
        chat = c.post("/api/chats", json={}, headers=h).json()
        flip(aws, read_only=True, banner="Maintenance until 14:00")
        assert wait_until(lambda: ready(c).get("read_only") is True, 5)
        assert ready(c)["banner"] == "Maintenance until 14:00"
        code, body = _send(c, h, chat["chat_id"], "hello")
        assert code == 503 and b"Maintenance until 14:00" in body
        assert c.post("/api/projects", json={"name": "x"}, headers=h).status_code == 503
        assert c.delete("/api/chats/" + chat["chat_id"], headers=h).status_code == 503
        assert c.get("/api/chats/" + chat["chat_id"], headers=h).status_code == 200       # reading works
        assert c.post("/api/chats/{}/stop".format(chat["chat_id"]), headers=h).status_code == 200
        flip(aws, read_only=False)
        assert wait_until(lambda: ready(c).get("read_only") is False, 5)
        assert _send(c, h, chat["chat_id"], "hello")[0] == 200


def test_v1_open_can_be_switched_off_while_keys_still_work(aws, gw):
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        assert c.post("/v1/chat", json=body).status_code == 200
        flip(aws, v1_open=False)
        assert wait_until(lambda: c.post("/v1/chat", json=body).status_code == 401, 5)
        assert c.post("/v1/chat", json=body, headers={"x-api-key": API_KEY}).status_code == 200


def test_pause_background_and_brownout(aws, gw):
    internal = {"x-internal-token": "dev-internal-token"}
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        assert c.get("/internal/capacity", headers=internal).json()["background_ok"] is True
        flip(aws, pause_background=True, brownout=True)
        assert wait_until(lambda: c.get("/internal/capacity", headers=internal).json()["paused"] is True, 5)
        assert c.get("/internal/capacity", headers=internal).json()["background_ok"] is False
        r = c.post("/internal/complete", json={"messages": [{"role": "user", "content": "x"}]}, headers=internal)
        assert r.status_code == 503
        h = login(c, "brown")
        chat = c.post("/api/chats", json={}, headers=h).json()
        _send(c, h, chat["chat_id"], "long please", max_tokens=1000)
        assert fake_llama.OBS["requests"][-1]["max_tokens"] == 256         # BROWNOUT_MAX_TOKENS


def test_gateway_keeps_the_last_good_switches_when_dynamodb_fails(aws, gw):
    from app.main import app
    st = app.state.mcc
    flip(aws, banner="still here")
    assert wait_until(lambda: st.switches["banner"] == "still here", 5)

    class Broken:
        def get_item(self, **kw):
            raise RuntimeError("dynamodb down")
    real, st.store.t = st.store.t, Broken()
    try:
        import asyncio
        asyncio.run(st.refresh_switches())
        assert st.switches["banner"] == "still here"
    finally:
        st.store.t = real
