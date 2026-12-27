"""#1410: the remote transcript commit rejects wrong-typed SCALAR columns.

``_validate_remote_commit_rows`` shape-checked the JSON columns (#1386) but
never the scalar ones (``content``, ``tool_call_id``, ``say``,
``duration_ms``, ``created_at``). A dict/list value in a scalar column
passed validation, reached the INSERT, and crashed sqlite3 with
``ProgrammingError`` - not a ``RemoteProtocolError`` - so the route's
handler did not catch it and the client got a bare 500 with no
machine-readable code. The fix rejects wrong-typed scalars BEFORE the
transaction mutates anything, with ``invalid_message_shape`` -> 422.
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
async def plain_conversation():
    from backend.db.database import add_message, create_conversation

    conversation_id = await create_conversation("scalar-shape-test")
    await add_message(conversation_id, "user", "hello")
    await add_message(conversation_id, "assistant", "hi there")
    return conversation_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("content", {"nested": "dict"}),
        ("content", ["list", "of", "chunks"]),
        ("tool_call_id", {"id": "tc"}),
        ("say", ["say", "line"]),
        ("created_at", 1234567890),
        ("duration_ms", "1234"),
        ("duration_ms", {"ms": 1234}),
        ("duration_ms", True),  # bool is an int subclass - still not a scalar int
        # #1410 review follow-ups:
        ("content", None),  # explicit null: content column is NOT NULL -> IntegrityError 500
        ("duration_ms", 2**63),  # outside SQLite signed 64-bit -> OverflowError 500
        ("duration_ms", -(2**63) - 1),
    ],
)
async def test_commit_rejects_wrong_typed_scalar_columns(
    plain_conversation, field, bad_value
):
    """A wrong-typed scalar column is rejected with invalid_message_shape
    (422 over HTTP) BEFORE the transaction mutates anything - never the
    bare 500 the sqlite binding crash produced."""
    _set_host("hunter2")
    cid = plain_conversation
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
            {**row, field: bad_value} if i == 1 else row
            for i, row in enumerate(snapshot["messages"])
        ]
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": f"commit-1410-{field}-{type(bad_value).__name__}",
                "conversation": {},
                "messages": bad,
            },
        )
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["code"] == "invalid_message_shape"

        # The rejection is atomic: no row was touched, the transcript is
        # still the original two-message transcript.
        from backend.db.database import get_messages

        after = await get_messages(cid)
        assert [m["content"] for m in after] == ["hello", "hi there"]


@pytest.mark.asyncio
async def test_commit_still_accepts_valid_scalars_and_nulls(plain_conversation):
    """The guard rejects only wrong types: None and correct-typed values
    still commit cleanly (no regression for well-formed clients)."""
    _set_host("hunter2")
    cid = plain_conversation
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
        messages = [
            {**snapshot["messages"][0], "content": "edited hello"},
            {
                **snapshot["messages"][1],
                "content": "edited hi",
                "say": "a say line",
                "duration_ms": 4321,
                "tool_call_id": "tc-1",
            },
        ]
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": "commit-1410-valid",
                "conversation": {},
                "messages": messages,
            },
        )
        assert res.status_code == 200, res.text

        from backend.db.database import get_messages

        after = await get_messages(cid)
        assert [m["content"] for m in after] == ["edited hello", "edited hi"]
        assert after[1]["say"] == "a say line"
        assert after[1]["duration_ms"] == 4321
        assert after[1]["tool_call_id"] == "tc-1"

@pytest.mark.asyncio
async def test_commit_accepts_duration_ms_at_int64_boundaries(plain_conversation):
    """The 64-bit bound rejects only out-of-range values: the exact
    SQLite limits (-(2**63), 2**63 - 1) still commit and persist."""
    _set_host("hunter2")
    cid = plain_conversation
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
        messages = [
            {**snapshot["messages"][0], "duration_ms": 2**63 - 1},
            {**snapshot["messages"][1], "duration_ms": -(2**63)},
        ]
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers=_REMOTE_HEADERS,
            json={
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": "commit-1410-int64-bounds",
                "conversation": {},
                "messages": messages,
            },
        )
        assert res.status_code == 200, res.text

        from backend.db.database import get_messages

        after = await get_messages(cid)
        assert after[0]["duration_ms"] == 2**63 - 1
        assert after[1]["duration_ms"] == -(2**63)


@pytest.mark.asyncio
async def test_commit_rejects_lone_surrogate_content(plain_conversation):
    """A lone surrogate passes every isinstance(str) check but raises
    UnicodeEncodeError in the request hash (ensure_ascii=False + utf-8),
    before open_db(). The hash maps it to invalid_message_shape (422)
    instead of a bare 500, and nothing is mutated."""
    _set_host("hunter2")
    cid = plain_conversation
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
            {**snapshot["messages"][0], "content": "\ud800"},
            snapshot["messages"][1],
        ]
        # A real client puts the lone surrogate on the wire as the JSON
        # escape \ud800 (httpx json= would refuse to encode it raw);
        # ensure_ascii=True produces exactly that wire form.
        import json as _json

        wire = _json.dumps(
            {
                "lease_token": lease["lease_token"],
                "revision": snapshot["revision"],
                "commit_id": "commit-1410-surrogate",
                "conversation": {},
                "messages": bad,
            }
        ).encode("ascii")
        res = await c.post(
            f"/api/remote/conversations/{cid}/commit",
            headers={**_REMOTE_HEADERS, "Content-Type": "application/json"},
            content=wire,
        )
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["code"] == "invalid_message_shape"

        from backend.db.database import get_messages

        after = await get_messages(cid)
        assert [m["content"] for m in after] == ["hello", "hi there"]
