"""#1014 / #1101 - LAN thin client: paired browser stance.

The four /api/remote/host/* routes are DELETED (the APK consumer is gone).
The interceptor namespace is refused on the LAN listener (409): that is
the desktop's browser-control surface, not a workspace tool.

ADR-0033 (owner decision, #1101) reversed ADR-0032's tool ban: a paired
browser has TOOL PARITY with the desktop it pairs to. /api/remote/exec
and DELETE /api/files are therefore NOT refused on the LAN listener, and
access_mode is on the PUT /api/config allowlist - the phone manages its
own run approvals. Pairing/hosting/credential admin stays desktop-only.

PUT /api/config from the LAN listener accepts only the owner's allowlist
(ui_scale, reasoning_effort, active_provider, max_steps, access_mode);
any other key refuses the whole request (403).

Tests run through the REAL LanDispatchApp dispatcher with a phone-shaped
client address, exactly as production delivers it.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import lan_host
from backend.agent.config import load_config, save_config
from backend.main import app

PASSPHRASE = "lan-1014-secret"
PHONE = ("192.168.1.55", 44444)
DESKTOP = ("127.0.0.1", 51000)
LAN_HOST = "desktop-ip"


def _phone_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=lan_host.LanDispatchApp(app), client=PHONE),
        base_url=f"http://{LAN_HOST}:8766",
    )


def _desktop_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=DESKTOP),
        base_url="http://127.0.0.1:8765",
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


# ---- A. host routes are gone ------------------------------------------------


async def test_host_routes_are_deleted(_clean):
    """The four /api/remote/host/* routes no longer exist (404)."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        create = await c.post("/api/remote/host/conversations",
                              json={"title": "phone chat"}, headers=headers)
        running = await c.get("/api/remote/host/running", headers=headers)
    assert create.status_code == 404
    assert running.status_code == 404


# ---- B. interceptor refused; tool routes open (ADR-0033) --------------------


async def test_paired_browser_refused_on_interceptor_status(_clean):
    """A paired phone gets 409 on GET /api/interceptor/status."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.get("/api/interceptor/status", headers=headers)
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "lan_control_surface_only"


async def test_paired_browser_reaches_remote_exec(_clean, tmp_path):
    """ADR-0033 tool parity: the phone reaches POST /api/remote/exec and
    the host runs the tool - not a 409 gate."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.post("/api/remote/exec",
                           json={"name": "read_file",
                                 "workspace": str(tmp_path),
                                 "args": {"path": "no-such-file.txt"}},
                           headers=headers)
    # 200 with an error payload = the route executed the tool; a 409
    # would mean the LAN refusal is still in place.
    assert res.status_code == 200, res.text
    assert "error" in res.json()


async def test_paired_browser_still_reaches_conversations(_clean):
    """Control: the same phone still gets 200 on /api/conversations."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.get("/api/conversations", headers=headers)
    assert res.status_code == 200


async def test_loopback_not_refused_on_interceptor_status(_clean):
    """Control: a loopback desktop caller is NOT refused on
    /api/interceptor/status (the gate is LAN-listener-keyed only)."""
    async with _desktop_client() as c:
        res = await c.get("/api/interceptor/status")
    assert res.status_code != 409


# ---- C. PUT /api/config allowlist -------------------------------------------


async def test_paired_browser_config_allowlisted_keys_pass(_clean):
    """ui_scale, reasoning_effort, active_provider, max_steps all pass."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.put("/api/config",
                          json={"ui_scale": 1.25,
                                "reasoning_effort": "high",
                                "active_provider": "openai",
                                "max_steps": 50},
                          headers=headers)
    assert res.status_code == 200, res.text


async def test_paired_browser_config_non_allowlisted_key_refused(_clean):
    """A request carrying ANY key outside the allowlist is refused (403)."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.put("/api/config",
                          json={"ui_scale": 1.0, "providers": {}},
                          headers=headers)
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "settings_desktop_only"


async def test_paired_browser_config_access_mode_allowed(_clean):
    """ADR-0033 (#1101): access_mode IS on the LAN allowlist — the owner
    decided a paired browser manages its own run approvals."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.put("/api/config",
                          json={"access_mode": "full"},
                          headers=headers)
    assert res.status_code == 200, res.text


async def test_desktop_loopback_config_unchanged(_clean):
    """Control: a desktop loopback save with any keys is unchanged."""
    async with _desktop_client() as c:
        res = await c.put("/api/config",
                          json={"ui_scale": 1.0, "max_steps": 30})
    assert res.status_code == 200, res.text

# ---- D. Review round (2026-12-08): agents admin + file deletion -------


async def test_paired_browser_reaches_delete_files(_clean, tmp_path):
    """ADR-0033 tool parity: DELETE /api/files is NOT refused on the LAN
    listener anymore — the route is reached (404 for a missing path,
    not a 409 gate)."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        res = await c.delete("/api/files",
                             params={"workspace": str(tmp_path), "path": "x.txt"},
                             headers=headers)
    assert res.status_code != 409, res.text


async def test_paired_browser_refused_on_agent_admin_writes(_clean):
    """Scheduled-agent administration writes are desktop-only (ADR-0032)."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        create = await c.post("/api/agents",
                              json={"name": "phone agent", "prompt": "go"},
                              headers=headers)
        retry = await c.put("/api/agents/retry",
                            json={"retry_count": 3, "retry_backoff_minutes": 5},
                            headers=headers)
    assert create.status_code == 409
    assert create.json()["detail"]["code"] == "lan_agents_desktop_only"
    assert retry.status_code == 409
    assert retry.json()["detail"]["code"] == "lan_agents_desktop_only"


@pytest.mark.asyncio
async def test_paired_browser_refused_on_instruction_writes(_clean):
    """Standing-instruction writes are desktop-only (ADR-0032).

    CodeRabbit review round: the agent id occupies parts[2], so these
    routes must match on parts[3] - the original guard tested the wrong
    segment and let POST/PATCH/DELETE reach the route handlers.
    """
    async with _phone_client() as c:
        token = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE, "name": "phone"})
                 ).json()["token"]
        headers = {lan_host.TOKEN_HEADER: token}
        post = await c.post("/api/agents/no-such-agent/instructions",
                            json={"content": "x"}, headers=headers)
        patch = await c.patch("/api/agents/no-such-agent/instructions/1",
                              json={"content": "x"}, headers=headers)
        delete = await c.delete("/api/agents/no-such-agent/instructions/1",
                                headers=headers)
    # 409 = the guard caught it; the old bug answered 404 from the handler.
    for res in (post, patch, delete):
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["code"] == "lan_agents_desktop_only"


async def test_paired_browser_agent_reads_and_run_still_pass(_clean):
    """Control: reads and "Run now" stay open on the LAN listener."""
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        listing = await c.get("/api/agents", headers=headers)
        run = await c.post("/api/agents/no-such-agent/run", headers=headers)
    assert listing.status_code == 200, listing.text
    # 404 = the route was reached (agent missing), NOT a 409 gate.
    assert run.status_code == 404


async def test_desktop_loopback_agent_admin_unchanged(_clean):
    """Control: the desktop loopback caller is not gated."""
    async with _desktop_client() as c:
        listing = await c.get("/api/agents")
        run = await c.post("/api/agents/no-such-agent/run")
    assert listing.status_code == 200, listing.text
    assert run.status_code == 404
