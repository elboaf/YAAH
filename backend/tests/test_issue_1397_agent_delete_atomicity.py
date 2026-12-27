"""#1397: DELETE /api/agents/{id} must be atomic across BOTH deletes.

#1389 claimed the route's lease check, the agent-row delete, and the
conversation delete ran inside one shared transaction. The claim was false
at the mid-handler seam: the helpers each opened their OWN connection and
committed independently (aiosqlite defaults to autocommit), so a lease
granted between the route's pre-check and delete_conversation's inner check
returned a correct 423 AFTER the agent row was durably gone - orphaning the
conversation + transcript behind a retry-DELETE that 404s.

The fix makes the transaction real: the route holds ONE open connection
with a BEGIN IMMEDIATE write lock, both deletes run on it via the ``db=``
parameter, and the single commit at the end is the only durability point.
Any failure after the agent-row delete rolls BOTH rows back.
"""
from datetime import datetime

import pytest

from backend.db.database import (
    acquire_remote_edit_lease,
    create_agent,
    create_conversation,
    get_agent,
    get_conversation_meta,
    get_remote_conversation_snapshot,
)
from backend.tests.test_scheduler import make_agent


async def _pinned_agent(tmp_path):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    return conv, agent_row


@pytest.mark.asyncio
async def test_mid_handler_lease_refusal_rolls_back_both_rows(
    monkeypatch, tmp_path
):
    """A lease granted at the SEAM (after the route's pre-check, inside
    delete_conversation's inner check) must roll the agent-row delete back:
    423 lease_held, and BOTH rows survive - the pre-#1397 failure shape was
    423 + agent row gone + conversation orphaned."""
    from httpx import ASGITransport, AsyncClient

    from backend import main as main_mod
    from backend.db import database as dbmod
    from backend.main import app

    conv, agent_row = await _pinned_agent(tmp_path)

    real = main_mod.delete_conversation
    granted = {}

    async def faulted(cid, *, db=None):
        # A remote editor's acquire lands at the seam: standalone and
        # durable (its own connection, its own commit). The route's
        # BEGIN IMMEDIATE holds the write lock, so the grant runs on the
        # route's OWN connection instead - same transaction, same lock -
        # and the REAL delete_conversation inner check then refuses from
        # inside the route's open transaction: the exact seam the
        # pre-#1397 code failed at (its refusal came too late to roll the
        # independently-committed agent-row delete back). The uncommitted
        # lease rolls back WITH the transaction; the refusal is still the
        # real inner check's.
        import secrets
        import time as _time

        token = secrets.token_urlsafe(32)
        expires_at = int(_time.time()) + 120
        await db.execute(
            "INSERT INTO remote_edit_leases"
            "(conversation_id, lease_token, holder_id, expires_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(conversation_id) DO UPDATE SET"
            " lease_token=excluded.lease_token, holder_id=excluded.holder_id,"
            " expires_at=excluded.expires_at",
            (cid, token, "phone-1", expires_at),
        )
        granted["lease"] = {"lease_token": token, "expires_at": expires_at}
        # The seam shape: a lease appears between the route's pre-check
        # and the conversation delete. Delegate to the REAL helper on the
        # route's own connection: its inner lease check refuses from
        # inside the route's open transaction, so this exercises the
        # new ``db=`` branch AND the route rollback together (raising the
        # refusal directly here would pass even if the helper stopped
        # checking leases). open_db rolls the transaction back - the
        # agent-row delete goes with it.
        return await real(cid, db=db)

    monkeypatch.setattr(main_mod, "delete_conversation", faulted)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{agent_row['id']}")

    assert r.status_code == 423, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "lease_held"
    assert detail["holder_id"] == "phone-1"

    # Atomic-by-refusal, at the seam this time: neither half landed.
    assert await get_agent(agent_row["id"]) is not None, (
        "the agent-row delete was not rolled back by the mid-handler refusal")
    assert await get_conversation_meta(conv) is not None, "conversation was orphaned"

    # The refusal is recoverable: the seam lease rolled back with the
    # route's transaction, so no lease is left behind and the retry
    # DELETE completes immediately - the retry-404 dead end never happens.
    assert granted["lease"]["lease_token"]
    # The faulted delete is STILL patched (the test's monkeypatch is live):
    # the retry must run the REAL delete_conversation. Restore it first.
    monkeypatch.setattr(main_mod, "delete_conversation", real)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r2 = await c.delete(f"/api/agents/{agent_row['id']}")
    assert r2.status_code == 200, r2.text
    assert await get_agent(agent_row["id"]) is None
    assert await get_conversation_meta(conv) is None


@pytest.mark.asyncio
async def test_non_lease_raise_rolls_back_both_rows(monkeypatch, tmp_path):
    """Any raised failure after the agent-row delete (not just lease
    refusals) rolls BOTH rows back: the route's transaction covers every
    exception, not only RemoteProtocolError."""
    from httpx import ASGITransport, AsyncClient

    from backend import main as main_mod
    from backend.main import app

    conv, agent_row = await _pinned_agent(tmp_path)

    async def boom(cid, *, db=None):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(main_mod, "delete_conversation", boom)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        with pytest.raises(RuntimeError, match="disk on fire"):
            await c.delete(f"/api/agents/{agent_row['id']}")

    assert await get_agent(agent_row["id"]) is not None, (
        "a raised delete did not roll the agent-row delete back")
    assert await get_conversation_meta(conv) is not None


@pytest.mark.asyncio
async def test_helpers_without_db_keep_standalone_behavior():
    """The ``db=`` parameter is additive: both helpers called WITHOUT it
    (the conversation-delete route, prompt_manifest fixtures) keep their
    standalone own-connection-commit behavior."""
    from backend.db.database import delete_agent, delete_conversation

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=".", conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    assert await delete_conversation(conv) is True
    assert await get_conversation_meta(conv) is None
    assert await delete_agent(agent_row["id"]) is True
    assert await get_agent(agent_row["id"]) is None


@pytest.mark.asyncio
async def test_db_parameter_participates_in_caller_transaction():
    """A caller holding an open transaction that rolls back after the
    helpers ran sees NEITHER delete - the helpers neither commit nor
    begin their own transaction when ``db`` is passed."""
    from backend.db import database as dbmod

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=".", conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    async with dbmod.open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        assert await dbmod.delete_agent(agent_row["id"], db=db) is True
        assert await dbmod.delete_conversation(conv, db=db) is True
        # A third connection must still see BOTH rows: the deletes are
        # uncommitted in the caller's transaction.
        assert await get_agent(agent_row["id"]) is not None
        assert await get_conversation_meta(conv) is not None
        with pytest.raises(RuntimeError, match="rollback the caller"):
            raise RuntimeError("rollback the caller's transaction")

    assert await get_agent(agent_row["id"]) is not None
    assert await get_conversation_meta(conv) is not None
