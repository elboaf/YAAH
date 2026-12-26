"""#1386: the remote transcript read/edit round-trips the structured columns.

Read side: ``get_remote_conversation_snapshot`` must decode ``meta`` and
``attachments`` exactly like ``get_messages`` does (dict/list shapes; None
when absent) - a raw JSON string re-expands the fire chip and makes the
attachment chip renderer iterate characters.

Commit side: ``commit_remote_conversation`` must persist ``meta``,
``attachments``, ``say``, and ``say_is_fallback`` from the message dicts, so
a remote edit round-trips every structured column unchanged except the
edited content (previously the fixed column list dropped all four and every
edit silently wiped them).
"""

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
async def fire_conversation():
    """A conversation shaped like a scheduled fire's transcript: a user row
    tagged meta.agent_prompt with structured attachments, plus an assistant
    row with a say line and a tool row with a duration (the columns a
    remote edit must not wipe)."""
    from backend.db.database import add_message, create_conversation

    conversation_id = await create_conversation("Fire chat")
    await add_message(
        conversation_id,
        "user",
        "run the nightly summary",
        attachments=[{"name": "notes.md", "size": 128, "content": "hello"}],
        meta={"agent_prompt": True},
    )
    await add_message(
        conversation_id,
        "assistant",
        "Done.",
        say="nightly summary finished",
        say_is_fallback=False,
    )
    await add_message(
        conversation_id,
        "tool",
        '{"todos": []}',
        tool_call_id="tc1",
        duration_ms=1234,
    )
    return conversation_id


@pytest.mark.asyncio
async def test_snapshot_decodes_meta_and_attachments_like_get_messages(fire_conversation):
    from backend.db.database import get_messages, get_remote_conversation_snapshot

    cid = fire_conversation
    snapshot = await get_remote_conversation_snapshot(cid)
    assert snapshot is not None
    messages = snapshot["messages"]

    fire = messages[0]
    # Decoded shapes, exactly as get_messages decodes them.
    assert fire["meta"] == {"agent_prompt": True}
    assert fire["attachments"] == [{"name": "notes.md", "size": 128, "content": "hello"}]

    # Parity with the local read path (the spec's contract).
    local = await get_messages(cid)
    assert fire["meta"] == local[0]["meta"]
    assert fire["attachments"] == local[0]["attachments"]

    # Rows without the columns come back None, not a string and not a crash.
    assert messages[1]["meta"] is None
    assert messages[1]["attachments"] is None


@pytest.mark.asyncio
async def test_snapshot_route_serves_decoded_columns_over_http(fire_conversation):
    _set_host("hunter2")
    cid = fire_conversation
    async with await _client() as c:
        res = await c.get(
            f"/api/remote/conversations/{cid}/snapshot", headers=_REMOTE_HEADERS
        )
        assert res.status_code == 200
        fire = res.json()["messages"][0]
        assert fire["meta"] == {"agent_prompt": True}
        assert fire["attachments"][0]["name"] == "notes.md"


@pytest.mark.asyncio
async def test_commit_persists_structured_columns_round_trip(fire_conversation):
    _set_host("hunter2")
    cid = fire_conversation
    async with await _client() as c:
        snapshot = (
            await c.get(
                f"/api/remote/conversations/{cid}/snapshot", headers=_REMOTE_HEADERS
            )
        ).json()
        lease = (
            await c.post(
                f"/api/remote/conversations/{cid}/lease",
                headers=_REMOTE_HEADERS,
                json={"revision": snapshot["revision"], "holder_id": "client-a"},
            )
        ).json()
        messages = snapshot["messages"]
        # The client edits ONLY the content - every structured column rides
        # back unchanged, exactly as saveEditing now forwards them.
        edited = [
            {**messages[0], "content": "edited fire prompt"},
            {**messages[1], "content": "edited reply"},
            {**messages[2], "content": "edited tool output"},
        ]
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": "commit-1386-roundtrip",
                "conversation": {"title": "Fire chat"},
                "messages": edited,
            },
        )
        assert res.status_code == 200

        from backend.db.database import get_messages

        after = await get_messages(cid)
        # Content changed as edited...
        assert [m["content"] for m in after] == [
            "edited fire prompt",
            "edited reply",
            "edited tool output",
        ]
        # ...and every structured column survived the commit untouched.
        assert after[0]["meta"] == {"agent_prompt": True}
        assert after[0]["attachments"] == [
            {"name": "notes.md", "size": 128, "content": "hello"}
        ]
        assert after[1]["say"] == "nightly summary finished"
        assert after[1]["say_is_fallback"] == 0  # add_message's 1/0/None contract
        assert after[2]["tool_call_id"] == "tc1"
        assert after[2]["duration_ms"] == 1234


@pytest.mark.asyncio
async def test_commit_accepts_missing_structured_columns(fire_conversation):
    """Old clients that send no structured keys still commit cleanly (the
    columns stay NULL; nothing raises)."""
    _set_host("hunter2")
    cid = fire_conversation
    async with await _client() as c:
        snapshot = (
            await c.get(
                f"/api/remote/conversations/{cid}/snapshot", headers=_REMOTE_HEADERS
            )
        ).json()
        lease = (
            await c.post(
                f"/api/remote/conversations/{cid}/lease",
                headers=_REMOTE_HEADERS,
                json={"revision": snapshot["revision"], "holder_id": "client-a"},
            )
        ).json()
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": "commit-1386-minimal",
                "conversation": {},
                "messages": [{"id": 1, "role": "user", "content": "plain"}],
            },
        )
        assert res.status_code == 200

        from backend.db.database import get_messages

        after = await get_messages(cid)
        assert len(after) == 1
        assert after[0]["meta"] is None
        assert after[0]["attachments"] is None
        assert after[0]["say"] is None
        assert after[0]["say_is_fallback"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "bad_value", "code"),
    [
        ("attachments", "not an array", "invalid_attachments"),
        ("attachments", [{"size": 3}], "invalid_attachments"),
        ("meta", "raw JSON text from an older owner", "invalid_meta"),
        ("images", {"path": "x.png"}, "invalid_images"),
        ("tool_calls", "[]", "invalid_tool_calls"),
        ("sub_agent_transcript", "text", "invalid_sub_agent_transcript"),
    ],
)
async def test_commit_rejects_wrong_shaped_structured_columns(
    fire_conversation, field, bad_value, code
):
    """#1386 review: the commit persists the structured columns as JSON, so
    a wrong-shaped value must be REJECTED before any row is touched - an
    older owner returning JSON text in these columns must not poison the
    stored rows as a successful revision."""
    _set_host("hunter2")
    cid = fire_conversation
    async with await _client() as c:
        snapshot = (
            await c.get(
                f"/api/remote/conversations/{cid}/snapshot", headers=_REMOTE_HEADERS
            )
        ).json()
        lease = (
            await c.post(
                f"/api/remote/conversations/{cid}/lease",
                headers=_REMOTE_HEADERS,
                json={"revision": snapshot["revision"], "holder_id": "client-a"},
            )
        ).json()
        bad = [
            {**row, field: bad_value} if i == 0 else row
            for i, row in enumerate(snapshot["messages"])
        ]
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": f"commit-badshape-{field}-{code}",
                "conversation": {"title": "Fire chat"},
                "messages": bad,
            },
        )
        assert res.status_code == 422
        assert res.json()["detail"]["code"] == code

        # The rejection is atomic: no row was touched, the transcript is
        # still the original fire transcript.
        from backend.db.database import get_messages

        after = await get_messages(cid)
        assert after[0]["meta"] == {"agent_prompt": True}
        assert after[0]["attachments"] == [
            {"name": "notes.md", "size": 128, "content": "hello"}
        ]
