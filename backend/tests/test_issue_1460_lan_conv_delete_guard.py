"""#1460 review (CodeRabbit, major/security): the conversation-delete
route enforces the desktop-only agent-administration policy (ADR-0033).

#1415's remedy A lets DELETE /api/conversations/{id} remove the pinned
agent rows with the conversation. The middleware's /api/agents guard does
not cover this alternate path, so the route refuses a paired-LAN delete
of a pinned-agent conversation (409 lan_agents_desktop_only) while
ordinary chat deletes stay open on the LAN listener.

Tests run through the REAL LanDispatchApp dispatcher with a phone-shaped
client address, exactly as production delivers it (the #988/#1014 shape).
"""

from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import lan_host
from backend.agent.config import load_config, save_config
from backend.db.database import (
    create_agent,
    create_conversation,
    get_agent,
    get_conversation_meta,
)
from backend.main import app
from backend.tests.test_scheduler import make_agent

PASSPHRASE = "lan-1460-secret"
PHONE = ("192.168.1.55", 44444)
DESKTOP = ("127.0.0.1", 51000)
LAN_HOST = "desktop-ip"


def _phone_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=lan_host.LanDispatchApp(app), client=PHONE),
        base_url=f"http://{LAN_HOST}:8766",
    )


@pytest.fixture
def _clean(monkeypatch):
    saved = load_config()
    save_config({"remote": {"passphrase": PASSPHRASE},
                 "lan_hosting": {"enabled": True, "port": 8766}})
    monkeypatch.setattr(lan_host, "suppressed", lambda: False)
    lan_host._sessions.clear()
    lan_host._loaded = True
    yield
    lan_host._sessions.clear()
    save_config(saved)


async def _pair(name: str = "phone") -> str:
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair",
                           json={"passphrase": PASSPHRASE, "name": name})
        assert res.status_code == 200, res.text
        return res.json()["token"]


@pytest.mark.asyncio
async def test_paired_lan_delete_of_a_pinned_agent_chat_is_refused(_clean, tmp_path):
    """A paired browser may NOT delete an agent's pinned conversation:
    the delete now removes the agent definition (remedy A), which ADR-0033
    keeps desktop-only."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.delete(f"/api/conversations/{conv}", headers=headers)
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "lan_agents_desktop_only"
    # Both rows survive the refusal.
    assert await get_conversation_meta(conv) is not None
    assert await get_agent(agent_row["id"]) is not None


@pytest.mark.asyncio
async def test_paired_lan_delete_of_an_ordinary_chat_still_works(_clean):
    """Control: the guard is scoped to pinned-agent conversations - the
    phone deletes its own chats exactly as before."""
    conv = await create_conversation("phone chat", chat_type="chat")
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.delete(f"/api/conversations/{conv}", headers=headers)
    assert res.status_code == 200, res.text
    assert await get_conversation_meta(conv) is None