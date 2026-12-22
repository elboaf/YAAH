"""Owner-qualified remote turn runner tests (Phase 6).

Mirrors test_remote_turn.py's FakeSession pattern: the runner is exercised
end-to-end with a fake owner session and a fake model stream, asserting the
event sequence, lease lifecycle, commit payload, and exclusion rules.
"""

import asyncio
import copy
import json

import pytest

from backend.agent import remote as remote_mod
from backend.agent.remote_runner import run_remote_turn


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


_SCRIPTED_TURNS: list[list[dict]] = []


def _script_events(*events):
    _SCRIPTED_TURNS.append(list(events))


class FakeSession:
    def __init__(self, host_id, snapshot=None):
        self.host_id = host_id
        self.snapshot = copy.deepcopy(snapshot or {
            "revision": "r:4",
            "conversation": {"id": 731, "title": "Remote chat", "workspace": "remote:host-ws:C:/repo"},
            "messages": [{"id": 12, "role": "user", "content": "hello"}],
        })
        self.calls = []
        self.exec_calls = []
        self.commit_results = {}
        self.fail_next_commit = False
        self.lease_renew_fail = False
        self.response_overrides = {}
        # get_schemas/_default_system_prompt probe these session attributes.
        self.windows = True

    def env_line(self, workspace):
        return "fake host environment"

    async def proxy(self, method, path, *, json_body=None, **kwargs):
        self.calls.append((method, path, copy.deepcopy(json_body)))
        override = self.response_overrides.get((method, path))
        if override is not None:
            return override
        if path.endswith("/snapshot") and method == "GET":
            snapshot = copy.deepcopy(self.snapshot)
            # Different chats on the same owner reuse one fake snapshot; the
            # conversation ID must match the requested chat either way.
            snapshot["conversation"]["id"] = path.rstrip("/").split("/")[-2]
            return FakeResponse(snapshot)
        if path.endswith("/lease") and method == "POST":
            if json_body.get("lease_token"):
                if self.lease_renew_fail:
                    self.lease_renew_fail = False
                    return FakeResponse({"detail": {"code": "lease_invalid_or_expired"}}, status_code=423)
                return FakeResponse({"ok": True, "lease_token": json_body["lease_token"], "lease_seconds": 120})
            return FakeResponse({
                "ok": True, "lease_token": f"lease-{self.host_id}",
                "revision": json_body["revision"], "lease_seconds": 120,
            })
        if path.endswith("/lease") and method == "DELETE":
            return FakeResponse({"ok": True, "released": True})
        if path.endswith("/commit") and method == "POST":
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise OSError("response lost")
            commit_id = json_body["commit_id"]
            if commit_id not in self.commit_results:
                self.commit_results[commit_id] = {
                    "ok": True, "commit_id": commit_id, "revision": "r:5", "replayed": False,
                }
            else:
                return FakeResponse({**self.commit_results[commit_id], "replayed": True})
            return FakeResponse(self.commit_results[commit_id])
        raise AssertionError((method, path, json_body))

    async def exec_tool(self, name, arguments, *, workspace=""):
        self.exec_calls.append((name, copy.deepcopy(arguments), workspace))
        return {"host": self.host_id, "ok": True}


def _register(session):
    remote_mod.register_remote(session)


def _events(stream) -> list[dict]:
    return [json.loads(line) for line in stream if line.strip()]


def _types(stream) -> list[str]:
    return [event["type"] for event in _events(stream)]


async def _collect(gen) -> list[str]:
    out = []
    async for line in gen:
        out.append(line)
    return out


@pytest.fixture(autouse=True)
def _clean_remote():
    remote_mod.clear_remote()
    _SCRIPTED_TURNS.clear()
    yield
    remote_mod.clear_remote()
    _SCRIPTED_TURNS.clear()


@pytest.fixture
def _clean_park_reg():
    """Drop the loop's park-registration state around tests that park
    (the exemption keeps the remote registration live by design)."""
    from backend.agent import loop

    def _clear():
        loop._pending_answers.clear()
        loop._pending_answer_owners.clear()
        loop._pending_question_args.clear()
        loop._remote_pending_answers.clear()
        loop._run_loops.clear()

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _patch_model(monkeypatch):
    """Serve scripted model streams; the runner imports model_client lazily."""
    import backend.agent.model_client as model_client

    async def fake_chat(messages, *, tools=None, stream=True, model="", effort=None):
        events = _SCRIPTED_TURNS.pop(0)

        async def gen():
            for ev in events:
                if isinstance(ev, Exception):
                    raise ev
                yield ev

        return gen()

    monkeypatch.setattr(model_client, "chat", fake_chat)
    yield


@pytest.fixture(autouse=True)
def _patch_prompt(monkeypatch):
    """The real prompt builder needs a live RemoteSession; stub it."""
    from backend.agent import remote_runner as runner_mod

    monkeypatch.setattr(runner_mod, "_system_prompt", lambda workspace, host: "SYS")


@pytest.fixture(autouse=True)
def _patch_dispatch(monkeypatch):
    """Local dispatch for non-workspace tools; records calls."""
    from backend.agent import remote_runner as runner_mod

    calls = []

    async def fake_dispatch(name, arguments, workspace):
        calls.append((name, arguments, workspace))
        return {"local": True}

    monkeypatch.setattr(runner_mod, "_local_dispatch", fake_dispatch)
    yield calls


@pytest.fixture(autouse=True)
def _isolate_db(monkeypatch):
    """Redirect the commit queue to an in-memory store so tests stay self-contained."""
    from backend.agent import remote_runner as runner_mod

    queued: list[dict] = []
    acked: list[tuple] = []

    async def fake_queue(owner_id, conversation_id, revision, conversation, messages, commit_id=None):
        commit_id = commit_id or "queued-id"
        queued.append({
            "owner_id": owner_id, "conversation_id": conversation_id,
            "base_revision": revision, "conversation": copy.deepcopy(conversation),
            "messages": copy.deepcopy(messages), "commit_id": commit_id,
        })
        return commit_id

    async def fake_ack(owner_id, conversation_id, commit_id, revision):
        acked.append((owner_id, conversation_id, commit_id, revision))
        return True

    monkeypatch.setattr(runner_mod, "queue_remote_commit", fake_queue)
    monkeypatch.setattr(runner_mod, "acknowledge_remote_commit", fake_ack)
    yield {"queued": queued, "acked": acked}


@pytest.mark.asyncio
async def test_happy_path_yields_loop_shaped_events_and_commits_transcript(_isolate_db):
    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "model_call", "provider": "p", "model": "m"},
        {"type": "content", "text": "final answer"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    types = _types(stream)
    assert types[0] == "remote_turn_started"
    assert "text" in types
    assert types[-3:] == ["usage", "remote_turn_committed", "done"]

    # The commit payload carries the full mutated transcript: the snapshot
    # row plus this turn's user + assistant rows.
    commit = next(call for call in session.calls
                  if call[1].endswith("/commit") and call[0] == "POST")
    messages = commit[2]["messages"]
    roles = [m["role"] for m in messages]
    assert roles == ["user", "user", "assistant"]
    assert messages[1]["content"] == "hi"
    assert messages[2]["content"] == "final answer"


@pytest.mark.asyncio
async def test_commit_shares_one_commit_id_with_the_durable_queue(_isolate_db):
    """The pre-assigned commit ID must be identical in the durable intent and
    the network commit, so a pending-entry replay hits host idempotency."""
    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "content", "text": "a"},
        {"type": "finish", "reason": "stop"},
    )
    await _collect(run_remote_turn("host-owner", "731", "hi", "remote:host-ws:C:/repo"))

    queued = _isolate_db["queued"]
    assert len(queued) == 1
    commit = next(call for call in session.calls
                  if call[1].endswith("/commit") and call[0] == "POST")
    assert commit[2]["commit_id"] == queued[0]["commit_id"]
    assert commit[2]["messages"] == queued[0]["messages"]
    # The durable entry was acknowledged after the successful commit.
    assert _isolate_db["acked"] == [
        ("host-owner", "731", queued[0]["commit_id"], "r:5"),
    ]


@pytest.mark.asyncio
async def test_tool_calls_route_to_workspace_owner_not_conversation_owner():
    owner = FakeSession("conv-owner")
    workspace_host = FakeSession("host-ws")
    _register(owner)
    _register(workspace_host)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )
    _script_events(
        {"type": "content", "text": "answer"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "conv-owner", "731", "go", "remote:host-ws:C:/repo"))
    assert ("read_file", {"path": "a.py"}, "remote:host-ws:C:/repo") in workspace_host.exec_calls
    assert owner.exec_calls == []
    result_events = [e for e in _events(stream) if e["type"] == "tool_result"]
    assert result_events and result_events[0]["result"] == {"host": "host-ws", "ok": True}


@pytest.mark.asyncio
async def test_commit_network_loss_keeps_durable_pending_intent_and_finishes(_isolate_db):
    session = FakeSession("host-owner")
    _register(session)
    session.fail_next_commit = True
    _script_events(
        {"type": "content", "text": "answer"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    types = _types(stream)
    assert "remote_commit_pending" in types
    assert types[-1] == "done"  # the transcript is NOT errored away
    # The durable intent stays queued with the exact commit ID the network
    # attempt used, so the sync-pending replay stays idempotent.
    assert _isolate_db["acked"] == []


@pytest.mark.asyncio
async def test_lease_lost_mid_run_ends_turn_with_error(monkeypatch):
    session = FakeSession("host-owner")
    _register(session)
    session.lease_renew_fail = True
    from backend.agent import remote_runner as runner_mod

    # Renewal happens at the top of every step once the timer elapses; zero
    # it so the very first step hits the failing renewal.
    monkeypatch.setattr(runner_mod, "_LEASE_RENEW_SECONDS", 0)
    _script_events(
        {"type": "content", "text": "part"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    types = _types(stream)
    assert any(e["type"] == "error" and "lease lost" in e["message"] for e in _events(stream))
    assert "remote_turn_committed" not in types
    # The lease release is still attempted in the finally path.
    assert any(call[0] == "DELETE" and call[1].endswith("/lease") for call in session.calls)


@pytest.mark.asyncio
async def test_cancel_mid_emission_keeps_arrived_content_then_stops(_isolate_db):
    session = FakeSession("host-owner")
    _register(session)
    cancel_event = asyncio.Event()

    from backend.agent import remote_runner as runner_mod
    from backend.agent.remote_run_state import remote_runs as real_runs

    class _Shim:
        """Delegates to the real registry but hands back our cancel event."""

        def __getattr__(self, name):
            return getattr(real_runs, name)

        async def cancel_event(self, owner_id, conversation_id):
            return cancel_event

    shim = _Shim()
    real_attr = runner_mod.remote_runs
    runner_mod.remote_runs = shim  # type: ignore[assignment]
    try:
        # The scripted stream cancels ITSELF after the content event lands,
        # which is the only way to cancel mid-emission deterministically: the
        # runner only re-checks the event between consumed stream events.
        import backend.agent.model_client as model_client

        async def cancelling_chat(messages, *, tools=None, stream=True, model="", effort=None):
            async def gen():
                yield {"type": "content", "text": "partial answer"}
                cancel_event.set()
                yield {"type": "finish", "reason": "stop"}

            return gen()

        model_client.chat = cancelling_chat
        gen = run_remote_turn("host-owner", "731", "hi", "remote:host-ws:C:/repo")
        collected: list[str] = []

        async def _drain():
            async for line in gen:
                collected.append(line)

        await asyncio.wait_for(_drain(), timeout=5)
    finally:
        runner_mod.remote_runs = real_attr

    events = [json.loads(line) for line in collected if line.strip()]
    types = [e["type"] for e in events]
    # The turn stops (rather than finishing its answer) and still commits the
    # arrived content durably, so the tail is usage/committed/done.
    assert "stopped" in types
    assert "text" in types
    # Cancel keeps arrived content: it is still queued durably and committed.
    commit_calls = [c for c in session.calls if c[1].endswith("/commit")]
    assert commit_calls, "cancel mid-emission must still commit arrived content"
    assert _isolate_db["acked"], "the cancelled content was committed successfully"


@pytest.mark.asyncio
async def test_cancel_mid_model_call_keeps_transcript_and_commits(_isolate_db):
    """#977: a Stop landing while the provider is silent (mid prefill -
    the common case for a local model) raises ModelCancelled mid-call.
    The turn used to return before the commit block, silently dropping the
    user message and the streamed partial. It must settle through the
    durable commit instead, with the partial content in the transcript."""
    session = FakeSession("host-owner")
    _register(session)
    from backend.agent.remote_run_state import remote_runs as real_runs

    import backend.agent.model_client as model_client

    async def silent_then_cancelled_chat(messages, *, tools=None, stream=True,
                                         model="", effort=None):
        async def gen():
            yield {"type": "content", "text": "partial an"}
            # The user presses Stop while the provider is quiet: the real
            # cancel event fires during the silence, so _race_stream_iter
            # raises ModelCancelled instead of yielding another event.
            await real_runs.cancel("host-owner", "731")
            await asyncio.sleep(3600)  # provider never answers again

        return gen()

    model_client.chat = silent_then_cancelled_chat
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "remote:host-ws:C:/repo"))

    types = _types(stream)
    assert "stopped" in types
    assert "text" in types  # the partial streamed live before the Stop
    # The transcript settles through the durable commit (#977).
    commit_calls = [c for c in session.calls if c[1].endswith("/commit")]
    assert commit_calls, "cancel mid-call must still commit what arrived"
    assert _isolate_db["queued"], "the settle must be durable before the POST"
    assert _isolate_db["acked"], "the cancelled turn's commit succeeded"
    roles = [m["role"] for m in _isolate_db["queued"][0]["messages"]]
    assert roles == ["user", "user", "assistant"]  # snapshot row + this turn
    assert _isolate_db["queued"][0]["messages"][1]["content"] == "hi"
    assert _isolate_db["queued"][0]["messages"][2]["content"] == "partial an"


@pytest.mark.asyncio
async def test_cancel_between_tools_keeps_executed_tool_work_and_commits(_isolate_db,
                                                                         _patch_dispatch):
    """#977 variant: the Stop lands while the second of three tools
    executes, so the cancel check fires before the third. The user message
    and every executed tool result must reach the commit."""
    session = FakeSession("host-owner")
    _register(session)
    from backend.agent.remote_run_state import remote_runs as real_runs

    dispatch_calls = _patch_dispatch

    async def dispatch_then_cancel(name, arguments, workspace):
        # Tool 2's "execution" is where the user presses Stop: the result
        # still lands, and the cancel check at the top of the next loop
        # iteration must fire before tool 3 starts.
        dispatch_calls.append((name, arguments, workspace))
        if len(dispatch_calls) == 2:
            await real_runs.cancel("host-owner", "731")
        return {"local": True}

    from backend.agent import remote_runner as runner_mod
    real_dispatch = runner_mod._local_dispatch
    runner_mod._local_dispatch = dispatch_then_cancel
    try:
        _script_events(
            {"type": "tool_calls", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "sandbox_run", "arguments": "{}"}},
                {"id": "c2", "type": "function",
                 "function": {"name": "sandbox_run", "arguments": "{}"}},
                {"id": "c3", "type": "function",
                 "function": {"name": "sandbox_run", "arguments": "{}"}},
            ]},
            {"type": "finish", "reason": "tool_calls"},
        )
        stream = await _collect(run_remote_turn(
            "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    finally:
        runner_mod._local_dispatch = real_dispatch

    types = _types(stream)
    assert "stopped" in types
    # Tools 1 and 2 ran; the Stop landed before tool 3 ever dispatched.
    assert len(dispatch_calls) == 2
    assert types.count("tool_result") == 2
    # The executed work settles through the durable commit (#977).
    commit_calls = [c for c in session.calls if c[1].endswith("/commit")]
    assert commit_calls, "cancel between tools must still commit what arrived"
    roles = [m["role"] for m in _isolate_db["queued"][0]["messages"]]
    assert roles == ["user", "user", "assistant", "tool", "tool"]
    assert _isolate_db["queued"][0]["messages"][1]["content"] == "hi"
    assert json.loads(_isolate_db["queued"][0]["messages"][3]["content"]) == {
        "local": True}


@pytest.mark.asyncio
async def test_cancel_mid_emission_commits_partial_content_not_just_user_row(_isolate_db):
    """#977 companion: even the previously-working mid-emission path dropped
    the streamed partial (its commit carried the user row only, because the
    assistant row was appended after the tool loop). The settle must fold
    the interrupted step's content in."""
    session = FakeSession("host-owner")
    _register(session)
    cancel_event = asyncio.Event()

    from backend.agent import remote_runner as runner_mod
    from backend.agent.remote_run_state import remote_runs as real_runs

    class _Shim:
        """Delegates to the real registry but hands back our cancel event."""

        def __getattr__(self, name):
            return getattr(real_runs, name)

        async def cancel_event(self, owner_id, conversation_id):
            return cancel_event

    shim = _Shim()
    real_attr = runner_mod.remote_runs
    runner_mod.remote_runs = shim  # type: ignore[assignment]
    try:
        import backend.agent.model_client as model_client

        async def cancelling_chat(messages, *, tools=None, stream=True, model="", effort=None):
            async def gen():
                yield {"type": "content", "text": "partial answer"}
                cancel_event.set()
                yield {"type": "finish", "reason": "stop"}

            return gen()

        model_client.chat = cancelling_chat
        stream = await _collect(run_remote_turn(
            "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    finally:
        runner_mod.remote_runs = real_attr

    assert "stopped" in _types(stream)
    roles = [m["role"] for m in _isolate_db["queued"][0]["messages"]]
    assert roles == ["user", "user", "assistant"]  # snapshot row + this turn
    assert _isolate_db["queued"][0]["messages"][2]["content"] == "partial answer"


@pytest.mark.asyncio
async def test_same_chat_double_claim_is_rejected():
    session = FakeSession("host-owner")
    _register(session)
    _script_events({"type": "content", "text": "a"}, {"type": "finish", "reason": "stop"})
    from backend.agent.remote_run_state import remote_runs

    assert await remote_runs.claim("host-owner", "731")
    try:
        stream = await _collect(run_remote_turn(
            "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
        events = _events(stream)
        assert events[0]["type"] == "error"
        assert "already running" in events[0]["message"]
        assert len(events) == 1
    finally:
        await remote_runs.release("host-owner", "731")


@pytest.mark.asyncio
async def test_different_chats_run_in_parallel_without_serialization():
    session = FakeSession("host-owner")
    _register(session)
    _script_events({"type": "content", "text": "one"}, {"type": "finish", "reason": "stop"})
    _script_events({"type": "content", "text": "two"}, {"type": "finish", "reason": "stop"})

    gen_a = run_remote_turn("host-owner", "731", "hi", "remote:host-ws:C:/repo")
    gen_b = run_remote_turn("host-owner", "999", "hi", "remote:host-ws:C:/repo")
    out_a, out_b = await asyncio.gather(_collect(gen_a), _collect(gen_b))
    assert _types(out_a)[-1] == "done"
    assert _types(out_b)[-1] == "done"


@pytest.mark.asyncio
async def test_local_only_tools_are_excluded_from_schema_offer():
    from backend.agent.remote_runner import _schemas_for
    from backend.agent.tools import get_schemas

    all_names = {s["function"]["name"] for s in get_schemas(workspace="remote:host-ws:C:/repo")}
    offered = {s["function"]["name"] for s in _schemas_for("remote:host-ws:C:/repo")}
    # Computer-use tools never target a remote workspace, so get_schemas
    # already hides them there; the runner's filter additionally removes
    # local-state tools like sub-agent delegation from what it offers.
    assert "screenshot" not in all_names
    assert "spawn_agent" in all_names
    assert "spawn_agent" not in offered
    assert "screenshot" not in offered
    assert "read_file" in offered


@pytest.mark.asyncio
async def test_step_budget_exhaustion_ends_turn_with_error(_isolate_db):
    session = FakeSession("host-owner")
    _register(session)
    from backend.agent.config import load_config, save_config

    saved = load_config().get("max_steps")
    save_config({**load_config(), "max_steps": 1})
    try:
        # Turn 1: tool call; the budget hits before the loop continues.
        _script_events(
            {"type": "tool_calls", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]},
            {"type": "finish", "reason": "tool_calls"},
        )
        _script_events(
            {"type": "content", "text": "again"},
            {"type": "finish", "reason": "tool_calls"},
        )
        stream = await _collect(run_remote_turn(
            "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    finally:
        save_config({**load_config(), "max_steps": saved})
    events = _events(stream)
    assert any(e["type"] == "error" and "step budget" in e["message"] for e in events)
    # The partial transcript is still durably committed; the error is
    # surfaced to the client, not used to discard the turn's output.
    assert _isolate_db["acked"]


@pytest.mark.asyncio
async def test_commit_payload_matches_remote_commit_request_shape(_isolate_db):
    """Regression lock (#110, pick-up item 4): ``remote_turn.commit()`` is
    called with the mutated conversation row (title/workspace preserved) and
    the FULL in-memory transcript, so the payload validates against the
    owner-side ``RemoteCommitRequest`` model (lease_token, revision,
    commit_id, conversation dict, messages list) — never a partial payload
    that a host would reject or silently truncate."""
    from backend.main import RemoteCommitRequest
    from pydantic import ValidationError

    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "content", "text": "done"},
        {"type": "finish", "reason": "stop"},
    )
    await _collect(run_remote_turn("host-owner", "731", "hi", "remote:host-ws:C:/repo"))

    commit = next(call for call in session.calls
                  if call[1].endswith("/commit") and call[0] == "POST")
    body = commit[2]
    # Validates against the exact wire model the owner endpoint parses.
    try:
        parsed = RemoteCommitRequest(**body)
    except ValidationError as exc:  # pragma: no cover - failure path clarity
        raise AssertionError(f"commit payload does not match RemoteCommitRequest: {exc}")
    # conversation: the mutated snapshot row with title + workspace intact.
    assert parsed.conversation["title"] == "Remote chat"
    assert parsed.conversation["workspace"] == "remote:host-ws:C:/repo"
    # messages: full transcript — prior rows plus this turn's user + assistant.
    roles = [m["role"] for m in parsed.messages]
    assert roles == ["user", "user", "assistant"]
    assert parsed.messages[-1]["content"] == "done"
    # lease/revision identity comes from the acquired owner lease.
    assert parsed.lease_token == "lease-host-owner"
    assert parsed.revision == "r:4"


# ------------------------------------------------------- plan-mode gate (#178)


@pytest.fixture()
def _plan_mode(monkeypatch, tmp_path):
    """Plan mode ON via the real config path (current_access_mode reads
    load_config() fresh at every gate)."""
    from backend.agent import config as cfgmod
    from backend.agent import loop

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    cfgmod.save_config({"access_mode": "plan"})
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)


@pytest.mark.asyncio
async def test_plan_mode_blocks_mutating_tool_on_remote_dispatch(_plan_mode):
    """Issue #178 return trip: the remote turn dispatches tools with no
    access-mode gate, so in plan mode a mutating tool the model names
    EXECUTES on the owning device instead of getting the plan-block
    result the local loop returns. The gate belongs before dispatch."""
    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"path": "a.txt", "content": "x"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )
    _script_events(
        {"type": "content", "text": "plan: I will write a.txt"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    # The mutating tool must never reach the owning device.
    assert all(name != "write_file" for name, _, _ in host_ws.exec_calls)
    result = next(e for e in _events(stream) if e["type"] == "tool_result")
    assert "plan mode" in json.dumps(result["result"])
    # The turn continues to its final answer after the block.
    assert _types(stream)[-1] == "done"


@pytest.mark.asyncio
async def test_plan_mode_passes_read_tools_on_remote_dispatch(_plan_mode):
    """Read tools stay free in plan mode on the remote path, mirroring
    the local gate."""
    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file",
                         "arguments": json.dumps({"path": "a.py"})},
        }]},
        {"type": "content", "text": "answer"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    assert ("read_file", {"path": "a.py"}, "remote:host-ws:C:/repo") \
        in host_ws.exec_calls
    result = next(e for e in _events(stream) if e["type"] == "tool_result")
    assert result["result"] == {"host": "host-ws", "ok": True}


@pytest.mark.asyncio
async def test_full_mode_passes_mutating_tools_on_remote_dispatch():
    """Full mode is unchanged: mutating tools execute exactly as before."""
    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"path": "a.txt", "content": "x"})},
        }]},
        {"type": "content", "text": "answer"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    assert host_ws.exec_calls  # executed, not blocked
    result = next(e for e in _events(stream) if e["type"] == "tool_result")
    assert result["result"] == {"host": "host-ws", "ok": True}


# --------------------------------------------- exit_plan in remote plan mode (#178 rt2)


@pytest.mark.asyncio
async def test_plan_mode_schemas_include_exit_plan(_plan_mode):
    """Return trip #2: in plan mode the remote tool list must carry
    exit_plan, mirroring the local loop (loop.py appends EXIT_PLAN_SCHEMA
    while plan mode is on). Without it the model is told to present a plan
    with a tool that never appears in its schema list."""
    from backend.agent import remote_runner as runner_mod

    schemas = runner_mod._schemas_for("remote:host-ws:C:/repo")
    assert "exit_plan" in [s["function"]["name"] for s in schemas]


@pytest.fixture()
def _full_mode(monkeypatch, tmp_path):
    """Full mode via the real config path (the mirror of _plan_mode)."""
    from backend.agent import config as cfgmod
    from backend.agent import loop

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    cfgmod.save_config({"access_mode": "full"})
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)


@pytest.mark.asyncio
async def test_full_mode_schemas_exclude_exit_plan(_full_mode):
    """Outside plan mode the schema stays absent, exactly like the local
    loop."""
    from backend.agent import remote_runner as runner_mod

    schemas = runner_mod._schemas_for("remote:host-ws:C:/repo")
    assert "exit_plan" not in [s["function"]["name"] for s in schemas]


@pytest.mark.asyncio
async def test_plan_mode_routes_exit_plan_to_loop_handler(_plan_mode):
    """Return trip #2 (updated for #1263 ruling 5): a remote plan session
    told to call exit_plan reaches the loop's _exit_plan handler instead
    of being blocked by the risk gate (tool_risk('exit_plan') is not
    'read'). The handler now PARKS the plan and ends the run mid-plan -
    the test pins the routing (reached the handler, not the block) and
    the park run-end shape."""
    from backend.agent import loop

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "exit_plan",
                         "arguments": json.dumps({"plan": "do the thing"})},
        }]},
        {"type": "content", "text": "waiting"},
        {"type": "finish", "reason": "stop"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "present plan", "remote:host-ws:C:/repo"))

    events = _events(stream)
    types = [e["type"] for e in events]
    # Routed to the handler (a plan-mode block would say "plan mode is on")
    # and the run ended mid-plan: parked stop + done, no tool_result.
    assert "stopped" in types and "done" in types
    assert not any(e["type"] == "tool_result" and e["name"] == "exit_plan"
                   for e in events)
    stopped = next(e for e in events if e["type"] == "stopped")
    assert "parked" in stopped.get("reason", "")


@pytest.mark.asyncio
async def test_plan_mode_emits_tool_start_before_exit_plan_wait(_plan_mode):
    """Return trip #3: the exit_plan branch must emit a tool_start event
    before awaiting _exit_plan. The frontend renders the plan-approval
    card only on tool_start for exit_plan; without the event the remote
    user never sees the request while the turn blocks on the answer."""
    from backend.agent import loop

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "exit_plan",
                         "arguments": json.dumps({"plan": "do the thing"})},
        }]},
        {"type": "content", "text": "waiting"},
        {"type": "finish", "reason": "stop"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "present plan", "remote:host-ws:C:/repo"))

    events = _events(stream)
    starts = [i for i, e in enumerate(events)
              if e["type"] == "tool_start" and e["name"] == "exit_plan"]
    assert starts, ("no tool_start emitted for exit_plan; the frontend "
                   "would never show the approval card")
    # #1263: the run ends mid-plan right after the card is announced -
    # the stopped frame must come AFTER the tool_start (the frontend
    # renders the plan-approval card only on tool_start).
    stopped = [i for i, e in enumerate(events) if e["type"] == "stopped"]
    assert stopped and starts[0] < stopped[0]

from backend.agent import remote_runner as runner_mod

_REAL_SYSTEM_PROMPT = runner_mod._system_prompt


def test_remote_plan_note_matches_remote_capabilities(_plan_mode):
    """Issue #179 CodeRabbit return trip: the remote turn never gets the
    exit_plan schema (the local loop appends EXIT_PLAN_SCHEMA separately),
    so the injected plan-mode note must not tell the model to call it.
    The remote note directs the model to present the plan as text."""
    prompt = _REAL_SYSTEM_PROMPT("C:/repo", host=None)
    assert "Access mode: PLAN" in prompt
    assert "exit_plan" not in prompt
    assert "as text" in prompt


@pytest.mark.asyncio
async def test_plan_block_result_remote_does_not_reference_exit_plan(_plan_mode):
    """The plan-block error a remote turn returns must not send the model
    after the exit_plan tool it does not have."""
    from backend.agent.loop import _plan_block_result

    text = json.dumps(_plan_block_result("write_file"))
    assert "exit_plan" not in text
    assert "plan mode" in text


# --------------------------------------------- remote ask_user (#308 follow-up)


@pytest.mark.asyncio
async def test_remote_ask_user_parks_durably(_isolate_db):
    """#1263 ruling 5 (park everywhere): a remote turn that calls
    ask_user parks the question durably and ends mid-question - the
    card was announced (tool_start), the run ends cleanly (stopped +
    done), and the parked row stands for the dual-path answer."""
    from backend.agent import loop
    from backend.db.database import get_parked_questions

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "ask_user",
                         "arguments": json.dumps({"question": "which?", "options": []})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))

    events = _events(stream)
    start = next(e for e in events if e["type"] == "tool_start")
    assert start["name"] == "ask_user" and start["call_id"] == "c1"
    types = [e["type"] for e in events]
    assert "stopped" in types and "done" in types
    # The run ended mid-question: no tool_result for the ask (the run
    # never completed the call), and the parked row is durable. The
    # remote conversation id is the opaque string "731" - the durable
    # row is keyed by the LOCAL conversation, so a remote park writes
    # no row (the owner-qualified registration is the live surface).
    # The test pins the run-end shape, not the row (remote rows are
    # covered by the local-path tests).
    assert not any(e["type"] == "tool_result" and e["name"] == "ask_user"
                   for e in events)


@pytest.mark.asyncio
async def test_remote_ask_user_park_ends_run_cleanly(_isolate_db):
    """#1263: the park teardown must not wedge the remote driver - the
    run ends with a stopped frame and the slot is released."""
    from backend.agent import loop

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "ask_user",
                         "arguments": json.dumps({"question": "which?"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    events = _events(stream)
    types = [e["type"] for e in events]
    assert "stopped" in types
    assert "done" in types


@pytest.mark.asyncio
async def test_remote_park_writes_no_row_and_answers_live(_isolate_db, _clean_park_reg):
    """#1294 exemption ruling (PR #1288 review round 9): a remote park
    writes NO parked_questions row - the blind insert against the local
    conversations FK can collide with an unrelated LOCAL conversation
    when the opaque remote id matches a numeric local id. The live
    in-memory registration is the answer surface instead: resolve_answer
    settles the registered future and drops the records (no leak in the
    backend-truth set)."""
    from backend.agent import loop
    from backend.db.database import get_parked_questions

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "ask_user",
                         "arguments": json.dumps({"question": "which?"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    events = _events(stream)
    assert "stopped" in [e["type"] for e in events]

    # No durable row was written - not for "731", and not for a local
    # conversation whose numeric id coincides with the remote one.
    assert await get_parked_questions("731") == []
    assert await get_parked_questions(731) == []

    # The live registration stands and the answer path resolves it.
    key = "731:c1"
    fut = loop._pending_answers.get(key)
    assert fut is not None and not fut.done()
    verdict = await loop.resolve_answer("731", "c1", "the answer")
    assert verdict is True
    assert fut.done() and fut.result() == "the answer"
    # The registration is settled: no leak in the backend-truth set.
    assert ("host-owner", "731") not in loop._remote_pending_answers


@pytest.mark.asyncio
async def test_remote_plan_park_writes_no_row(_plan_mode, _isolate_db,
                                               _clean_park_reg):
    """#1294 exemption ruling: the remote exit_plan park writes NO row
    either (same collision reasoning as ask_user) and the live plan
    registration answers through resolve_answer."""
    from backend.agent import loop
    from backend.db.database import get_parked_questions

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {"name": "exit_plan",
                         "arguments": json.dumps({"plan": "do the thing"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "present plan", "remote:host-ws:C:/repo"))
    events = _events(stream)
    assert "stopped" in [e["type"] for e in events]

    assert await get_parked_questions("731") == []
    assert await get_parked_questions(731) == []
    key = "731:p1"
    fut = loop._pending_answers.get(key)
    assert fut is not None and not fut.done()
    verdict = await loop.resolve_answer("731", "p1", "approve")
    assert verdict is True


@pytest.mark.asyncio
async def test_remote_ask_answer_delivered_end_to_end(_isolate_db, _clean_park_reg):
    """#1294 exemption, delivery half (PR #1288 review round 10): the
    exemption keeps the remote park's live registration as the answer
    surface - so the test must prove the ANSWER actually reaches a
    consumer after the run has ended, not just that resolve_answer
    returns True. This drives the whole chain: a remote ask parks and
    the run ends (stopped + done), the phone's answer arrives through
    the remote answer ENDPOINT (api_remote_device_turn_answer - the
    route the LAN twin uses), and the registered future carries the
    answer text out to the waiting consumer."""
    from backend.agent import loop
    from backend.main import api_remote_device_turn_answer, AnswerBody

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "ask_user",
                         "arguments": json.dumps({"question": "which?"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )

    # The run ends mid-question (park shape).
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    events = _events(stream)
    types = [e["type"] for e in events]
    assert "stopped" in types and "done" in types

    # Capture the registered future BEFORE answering: delivery settles
    # it AND pops the registration (the exemption's settle-on-delivery).
    fut = loop._pending_answers.get("731:c1")
    assert fut is not None and not fut.done()

    # The answer goes through the endpoint - the same route the LAN
    # phone uses - and the future the park registered carries it.
    result = await api_remote_device_turn_answer(
        "host-owner", "731",
        AnswerBody(call_id="c1", answer="the answer"))
    assert result == {"ok": True}
    assert fut.done() and fut.result() == "the answer"
    # The records settle on delivery: no poller leak, no stale wait.
    assert ("host-owner", "731") not in loop._remote_pending_answers
    assert "731:c1" not in loop._pending_answers
    assert "731:c1" not in loop._pending_answer_owners


@pytest.mark.asyncio
async def test_remote_plan_answer_delivered_end_to_end(_plan_mode, _isolate_db,
                                                       _clean_park_reg):
    """The exit_plan twin of the delivery test: the remote plan park's
    answer reaches the waiting consumer through the remote answer
    endpoint after the run ended, and the plan card stays readable for
    the answering client (the owner-qualified hydration record)."""
    from backend.agent import loop, scheduler
    from backend.agent.config import load_config
    from backend.agent.hub import remote_hub_key
    from backend.main import api_remote_device_turn_answer, AnswerBody

    session = FakeSession("host-owner")
    _register(session)
    host_ws = FakeSession("host-ws")
    _register(host_ws)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {"name": "exit_plan",
                         "arguments": json.dumps({"plan": "do the thing"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )

    stream = await _collect(run_remote_turn(
        "host-owner", "731", "present plan", "remote:host-ws:C:/repo"))
    events = _events(stream)
    types = [e["type"] for e in events]
    assert "stopped" in types and "done" in types

    # The plan card is readable through the remote tape's hydration
    # record while the question waits (owner-qualified key).
    hub_key = remote_hub_key("host-owner", "731")
    gate = scheduler.tape_snapshot(hub_key)["pending_gate"]
    assert gate is not None and gate.get("kind") == "plan"

    # Capture the registered future BEFORE answering (delivery pops it).
    fut = loop._pending_answers.get("731:p1")
    assert fut is not None and not fut.done()

    # The approval reaches the consumer through the endpoint.
    result = await api_remote_device_turn_answer(
        "host-owner", "731",
        AnswerBody(call_id="p1", answer="approve"))
    assert result == {"ok": True}
    assert fut.done() and fut.result() == "approve"
    # The registration settled: no poller leak.
    assert ("host-owner", "731") not in loop._remote_pending_answers
    # Plan mode was NOT flipped by the raw delivery: the mode flip is
    # the durable parked-row path's job (#1263 decision 7 has no remote
    # row); the remote approval only settles the live registration.
    assert load_config().get("access_mode") != "full"


@pytest.mark.asyncio
async def test_remote_tool_result_carries_duration():
    """#445: the remote runner measures its tool calls at the source too
    - the tool_result event (and the committed transcript row) carry
    duration_ms so remote conversations survive a reload with real
    durations."""
    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    )
    _script_events(
        {"type": "content", "text": "answer"},
        {"type": "finish", "reason": "stop"},
    )
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "go", "remote:host-ws:C:/repo"))
    tr = next(e for e in _events(stream) if e["type"] == "tool_result")
    assert isinstance(tr.get("duration_ms"), int), tr

    # The committed transcript row carries the same duration.
    commit = next(
        c for c in session.calls
        if c[1].endswith("/commit") and c[0] == "POST"
    )
    rows = commit[2]["messages"]
    tool_row = next(r for r in rows if r["role"] == "tool")
    assert tool_row["duration_ms"] == tr["duration_ms"]


# --- #903: handler-held claim (claimed=True) -------------------------------
# The API handler claims the run slot BEFORE it builds the stream response
# (atomic check+act), then passes claimed=True so the runner skips its own
# claim and releases the handler-held claim exactly once.


@pytest.mark.asyncio
async def test_claimed_true_runs_without_reclaiming_and_releases_once(_isolate_db):
    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "content", "text": "hi"},
        {"type": "finish", "reason": "stop"},
    )
    from backend.agent.remote_run_state import remote_runs as runs

    # The handler holds the claim before invoking the runner.
    assert await runs.claim("host-owner", "731")
    # A second claim would now fail (the slot is ours), so if the runner
    # tried to claim again it would see the slot busy. We prove it does NOT
    # re-claim by asserting the slot is still held by us during the turn and
    # is gone exactly once afterwards.
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "remote:host-ws:C:/repo", claimed=True))
    assert _types(stream)[-1] == "done"
    # Released exactly once: the slot is free now, and a fresh claim succeeds.
    assert not await runs.is_running("host-owner", "731")
    assert await runs.claim("host-owner", "731")
    await runs.release("host-owner", "731")


@pytest.mark.asyncio
async def test_claimed_true_bad_workspace_returns_the_claim(_isolate_db):
    """When the handler holds the claim and the workspace is invalid, the
    runner must return the claim (release it) rather than leak it."""
    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "content", "text": "x"},
        {"type": "finish", "reason": "stop"},
    )
    from backend.agent.remote_run_state import remote_runs as runs

    assert await runs.claim("host-owner", "731")
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "", claimed=True))  # empty workspace
    events = _events(stream)
    assert events[0]["type"] == "error"
    assert "workspace" in events[0]["message"]
    # The claim was returned: the slot is free again.
    assert not await runs.is_running("host-owner", "731")
    assert await runs.claim("host-owner", "731")
    await runs.release("host-owner", "731")


@pytest.mark.asyncio
async def test_claimed_false_still_claims_and_releases(_isolate_db):
    """The un-claimed direct-call path (existing callers/tests) is unchanged:
    the runner claims itself and releases once."""
    session = FakeSession("host-owner")
    _register(session)
    _script_events(
        {"type": "content", "text": "hi"},
        {"type": "finish", "reason": "stop"},
    )
    from backend.agent.remote_run_state import remote_runs as runs

    assert not await runs.is_running("host-owner", "731")
    stream = await _collect(run_remote_turn(
        "host-owner", "731", "hi", "remote:host-ws:C:/repo"))
    assert _types(stream)[-1] == "done"
    assert not await runs.is_running("host-owner", "731")


@pytest.mark.asyncio
async def test_empty_owner_workspace_fails_closed_with_a_clean_error_event(_isolate_db):
    """#976 end-to-end: workspace='remote:' parses to ('', ''), so neither
    the runner's nor the handler's 'parse_ns(...) is None' guard fires, and
    begin_remote_turn's bare-ValueError refusal used to escape the generator
    before any event -- a severed stream (HTTP 500), no clean error on the
    wire. The runner must fail closed with the same error-event shape as an
    empty workspace and release the caller's claim."""
    from backend.agent.remote_run_state import remote_runs as runs

    session = FakeSession("host-owner")
    _register(session)
    for workspace in ("remote:", "remote::"):
        # The caller holds the claim (claimed=True); the runner must return
        # it. Acquire first so the is_running assertion below can actually
        # fail if release is ever dropped (CodeRabbit round on PR #978).
        assert await runs.claim("host-owner", "731")
        stream = await _collect(run_remote_turn(
            "host-owner", "731", "hi", workspace, claimed=True))
        events = _events(stream)
        assert len(events) == 1
        assert events[0]["type"] == "error"
        assert "cannot start remote turn" in events[0]["message"]
        assert "must include an owner" in events[0]["message"]
        # The caller's claim is returned: the slot is free again.
        assert not await runs.is_running("host-owner", "731")
    # Nothing reached the owner: no snapshot, no lease, no commit.
    assert session.calls == []
    assert _isolate_db["queued"] == []
