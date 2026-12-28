"""#1407: the remote commit path applies the #1058 persist-time repair.

``add_message`` repairs assistant tool-call arguments before persist
(``_sanitize_tool_calls`` -> ``repair_tool_call_args``), but
``commit_remote_conversation`` persisted the client's ``tool_calls``
verbatim: a thin-client commit carrying unparseable (or empty) arguments
stored a poisoned row no local write can produce, and every later
snapshot read and remote edit round-tripped the poison.

The fix runs the same repair on the commit's INSERT path, so a stored row
always carries parseable arguments.
"""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import remote as remote_mod
from backend.agent.config import load_config, save_config
from backend.main import app


@pytest.fixture(autouse=True)
def _no_remote_session():
    remote_mod.clear_remote()
    saved_devices = load_config().get("remote_devices", [])
    save_config({"remote_devices": []})
    yield
    remote_mod.clear_remote()
    save_config({"remote_devices": saved_devices})


def _set_host(passphrase: str):
    save_config(
        {"remote": {**load_config().get("remote", {}), "passphrase": passphrase}}
    )


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


_REMOTE_HEADERS = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": "hunter2"}


@pytest.fixture
async def toolcall_conversation():
    """A conversation with one assistant row carrying a tool call and one
    tool-result row answering it."""
    from backend.db.database import add_message, create_conversation

    conversation_id = await create_conversation("remote-commit-args")
    await add_message(
        conversation_id,
        "assistant",
        "",
        tool_calls=[
            {"id": "c1", "type": "function",
             "function": {"name": "bash", "arguments": '{"cmd": "ls"}'}}
        ],
    )
    await add_message(
        conversation_id, "tool", '{"ok": true}', tool_call_id="c1"
    )
    return conversation_id


def _poisoned(messages, arguments):
    """Return messages with the assistant tool call's arguments replaced."""
    out = [dict(m) for m in messages]
    for m in out:
        if m.get("tool_calls"):
            m["tool_calls"] = [
                {"id": "c2", "type": "function",
                 "function": {"name": "bash", "arguments": arguments}}
            ]
    return out


async def _commit_at(c, cid, revision, commit_id, messages):
    """Acquire a fresh lease at `revision` and commit messages over HTTP,
    exactly as the thin client does."""
    lease = (
        await c.post(
            f"/api/remote/conversations/{cid}/lease",
            headers=_REMOTE_HEADERS,
            json={"revision": revision, "holder_id": "client-a"},
        )
    ).json()
    assert "lease_token" in lease, lease
    res = await c.post(
        f"/api/remote/conversations/{cid}/commit",
        headers=_REMOTE_HEADERS,
        json={
            "lease_token": lease["lease_token"],
            "revision": revision,
            "commit_id": commit_id,
            "conversation": {},
            "messages": messages,
        },
    )
    assert res.status_code == 200, res.text
    # The client releases its lease after committing, so the next edit can
    # acquire a fresh one (the commit does not release it server-side).
    released = await c.request(
        "DELETE", f"/api/remote/conversations/{cid}/lease",
        headers=_REMOTE_HEADERS,
        json={"lease_token": lease["lease_token"]},
    )
    assert released.status_code == 200, released.text
    return res.json()


async def _snapshot(c, cid):
    return (
        await c.get(
            f"/api/remote/conversations/{cid}/snapshot", headers=_REMOTE_HEADERS
        )
    ).json()


def _stored_args(messages):
    """get_messages decodes tool_calls into a list of call dicts."""
    for m in messages:
        if m.get("tool_calls"):
            return m["tool_calls"][0]["function"]["arguments"]
    raise AssertionError("no stored tool call found")


@pytest.mark.asyncio
async def test_local_write_still_repairs_on_persist(toolcall_conversation):
    """The #1058 baseline: add_message stores the placeholder, never the
    malformed string."""
    from backend.db.database import add_message, get_messages

    cid = toolcall_conversation
    await add_message(
        cid, "assistant", "",
        tool_calls=[{"id": "c3", "type": "function",
                     "function": {"name": "bash", "arguments": '{"cmd":'}}],
    )
    stored = await get_messages(cid)
    args = _stored_args([m for m in stored if m["tool_calls"]][-1:])
    assert json.loads(args) == {
        "error": "tool arguments were unparseable or truncated before persist"
    }


@pytest.mark.asyncio
async def test_commit_repairs_unparseable_arguments(toolcall_conversation):
    """The #1407 fix: a commit carrying unparseable arguments stores the
    #1058 placeholder, and the poison never round-trips."""
    from backend.db.database import get_messages

    cid = toolcall_conversation
    _set_host("hunter2")
    async with await _client() as c:
        snapshot = await _snapshot(c, cid)
        result = await _commit_at(
            c, cid, snapshot["revision"], "commit-1407-malformed",
            _poisoned(snapshot["messages"], '{"cmd":'),
        )
    assert result["ok"] is True

    after = await get_messages(cid)
    args = _stored_args(after)
    json.loads(args)  # parses - the poison is gone
    assert json.loads(args) == {
        "error": "tool arguments were unparseable or truncated before persist"
    }


@pytest.mark.asyncio
async def test_commit_repairs_empty_arguments(toolcall_conversation):
    """#1233's empty-repair contract holds on the commit path too: an empty
    arguments string stores "{}", not the truncated placeholder."""
    from backend.db.database import get_messages

    cid = toolcall_conversation
    _set_host("hunter2")
    async with await _client() as c:
        snapshot = await _snapshot(c, cid)
        result = await _commit_at(
            c, cid, snapshot["revision"], "commit-1407-empty",
            _poisoned(snapshot["messages"], ""),
        )
    assert result["ok"] is True

    after = await get_messages(cid)
    assert _stored_args(after) == "{}"


@pytest.mark.asyncio
async def test_commit_leaves_valid_arguments_untouched(toolcall_conversation):
    """The repair is surgical: a parseable arguments string commits
    unchanged."""
    from backend.db.database import get_messages

    cid = toolcall_conversation
    _set_host("hunter2")
    async with await _client() as c:
        snapshot = await _snapshot(c, cid)
        result = await _commit_at(
            c, cid, snapshot["revision"], "commit-1407-valid",
            _poisoned(snapshot["messages"], '{"cmd": "ls -la"}'),
        )
    assert result["ok"] is True

    after = await get_messages(cid)
    assert _stored_args(after) == '{"cmd": "ls -la"}'


@pytest.mark.asyncio
async def test_second_untouched_edit_does_not_resurrect_the_poison(toolcall_conversation):
    """The issue's durability claim: after the repair lands, a second
    remote edit that re-sends the stored snapshot carries parseable
    arguments - the poison is not durable."""
    from backend.db.database import get_messages

    cid = toolcall_conversation
    _set_host("hunter2")
    async with await _client() as c:
        snapshot = await _snapshot(c, cid)
        await _commit_at(
            c, cid, snapshot["revision"], "commit-1407-round-1",
            _poisoned(snapshot["messages"], '{"cmd":'),
        )

        # A second client edits nothing but content; tool_calls ride back
        # from the snapshot read, which now hands back the repaired row.
        snapshot2 = await _snapshot(c, cid)
        result = await _commit_at(
            c, cid, snapshot2["revision"], "commit-1407-round-2",
            [dict(m) for m in snapshot2["messages"]],
        )
    assert result["ok"] is True

    after = await get_messages(cid)
    json.loads(_stored_args(after))  # still parseable


@pytest.mark.asyncio
async def test_commit_rejects_non_object_tool_call_function(toolcall_conversation):
    """#1407 review: a legacy row whose tool call's `function` is a truthy
    non-object (the pre-repair commit stored it verbatim) is rejected as a
    client error BEFORE any row is touched - not an unhandled AttributeError
    that rolls back the save as a bare 500. A malformed-arguments companion
    call rides the same row, proving argument STRINGS still repair."""
    from backend.db.database import get_messages

    cid = toolcall_conversation
    _set_host("hunter2")
    async with await _client() as c:
        snapshot = await _snapshot(c, cid)
        messages = [dict(m) for m in snapshot["messages"]]
        for m in messages:
            if m.get("tool_calls"):
                m["tool_calls"] = [
                    {"id": "c3", "type": "function", "function": "bash"},
                    {"id": "c4", "type": "function",
                     "function": {"name": "bash", "arguments": '{"cmd":'}},
                ]
        lease = (
            await c.post(
                f"/api/remote/conversations/{cid}/lease",
                headers=_REMOTE_HEADERS,
                json={"revision": snapshot["revision"], "holder_id": "client-badfn"},
            )
        ).json()
        assert "lease_token" in lease, lease
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": "commit-1407-badfn",
                "conversation": {},
                "messages": messages,
            },
        )
        await c.request(
            "DELETE", f"/api/remote/conversations/{cid}/lease",
            headers=_REMOTE_HEADERS,
            json={"lease_token": lease["lease_token"]},
        )
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["code"] == "invalid_tool_calls"
    # The rejected commit changed nothing: the stored rows are untouched.
    after = await get_messages(cid)
    assert json.loads(_stored_args(after))
