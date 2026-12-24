"""#1315: the pin/promote surface - agent_chat helper + schema-side gating.

Acceptance criteria (issue body + the grill-round defaults the owner
directed the implementation with):

1. A supported surface exists: agent_chat create/list/disable creates the
   agent+chat pair through the SAME normalized write path as
   POST /api/agents (db.create_agent_pair).
2. No raw-SQL need: the write-path invariants (normalize_workspace, the
   agent/chat pair, chat_type='agent') are enforced in code - a messy
   workspace input lands normalized on BOTH rows.
3. Conditional advertisement: a chat without a pinned agent never sees
   the timer/goal schemas, and its prose never names them; a pinned chat
   sees and names them.
4. The refusal becomes a remediation: set_followup/cancel_timer/set_goal/
   complete_goal errors in a plain chat name agent_chat and exactly what
   to pass; no auto-creation.
5. The helper acts only in the calling conversation's workspace; there is
   no attach-to-existing-chat surface.
6. The frozen head carries the pin gate (frozen_pinned_agent): a pin
   landing after a freeze refreezes instead of replaying stale bytes.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from backend.main import app
from backend.agent import loop, scheduler as sched_mod, tools
from backend.agent.goal_tools import GOAL_TOOLS
from backend.agent.tools import (
    AGENT_CHAT_TOOL,
    AGENT_SCOPED_TOOL_NAMES,
    CANCEL_TIMER_TOOL,
    SET_FOLLOWUP_TOOL,
    execute_tool,
    get_schemas,
)
from backend.db.database import (
    add_timer,
    create_agent,
    create_agent_pair,
    create_conversation,
    conversation_has_pinned_agent,
    get_agent,
    get_agent_for_conversation,
    get_conversation,
    get_conversation_meta,
    list_pending_timers,
    update_conversation,
)
from backend.tests.test_scheduler import make_agent

pytestmark = pytest.mark.asyncio


# ------------------------------------------------------- create_agent_pair (#382)


async def test_create_agent_pair_normalizes_workspace_on_both_rows(tmp_path):
    """The incident's ghost-workspace failure mode: a messy workspace
    input must land normalized on BOTH rows (the pair invariant + #382)."""
    messy = "  " + str(tmp_path / "proj") + "  "
    agent = await create_agent_pair(make_agent(workspace=messy, name="triage"))
    conv = await get_conversation(agent["conversation_id"])
    assert agent["workspace"] == str(tmp_path / "proj")
    assert conv["workspace"] == str(tmp_path / "proj")
    assert conv["chat_type"] == "agent"
    assert conv["title"] == "triage"


async def test_create_agent_pair_empty_workspace_is_default_both_rows():
    """'' means the Default pseudo-workspace: the CONVERSATIONS row stores
    NULL (#382 - the chat renders under Default, never vanishes) and the
    AGENTS row stores '' (its workspace column is NOT NULL; '' is the
    Default pseudo-workspace there) - exactly the api_agents_add contract
    before the helper existed."""
    agent = await create_agent_pair(make_agent(workspace="", name="default-chat"))
    conv = await get_conversation(agent["conversation_id"])
    assert agent["workspace"] == ""
    assert conv["workspace"] is None
    assert conv["chat_type"] == "agent"


async def test_create_agent_pair_sets_conversation_id_from_the_new_chat():
    """The pair invariant: conversation_id is set FROM the new chat row,
    never from the caller (a caller-supplied value is dropped)."""
    agent = await create_agent_pair(
        make_agent(name="paired", conversation_id=999999)
    )
    conv = await get_conversation_meta(agent["conversation_id"])
    assert conv is not None
    assert conv["chat_type"] == "agent"
    assert agent["conversation_id"] == conv["id"]
    assert await get_agent_for_conversation(agent["conversation_id"]) is not None


# ------------------------------------------------------- POST /api/agents parity


async def test_api_agents_add_still_creates_the_pair_normalized():
    """The refactor onto create_agent_pair keeps the API contract: the
    pair exists, normalized, with the agent's schedule computed."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/agents",
            json={
                "name": "api-pair",
                "prompt": "do the thing",
                "workspace": "",
                "enabled": False,
            },
        )
    assert resp.status_code == 200, resp.text
    view = resp.json()
    agent = await get_agent(view["id"])
    conv = await get_conversation_meta(agent["conversation_id"])
    assert conv["chat_type"] == "agent"
    assert conv["workspace"] is None  # '' -> Default (NULL), #382
    assert agent["workspace"] == ""   # agents.workspace is NOT NULL
    assert view["enabled"] is False
    sched_mod.stop_scheduler()


# ------------------------------------------------------- the executor (#1315)


async def test_agent_chat_create_returns_ids_and_pair():
    """grill default 2: the helper returns the created ids so the session
    can verify/report them; the pair resolves through the real lookup."""
    conv = await create_conversation("plain chat", workspace="C:/ws")
    result = await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "Triage Bot", "prompt": "watch the inbox"},
        "C:/ws",
        conversation_id=conv,
    )
    assert result["ok"] is True
    assert result["name"] == "Triage Bot"
    assert result["conversation_id"] != conv
    agent = await get_agent(result["agent_id"])
    assert agent["conversation_id"] == result["conversation_id"]
    assert await conversation_has_pinned_agent(result["conversation_id"])
    sched_mod.stop_scheduler()


async def test_agent_chat_create_default_schedule_is_60_min_not_immediate():
    """grill default 7: enabled=true, interval 60 minutes through the
    normalize_schedule clamp, first fire one full interval out."""
    conv = await create_conversation("plain chat", workspace="C:/ws")
    result = await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "hourly", "prompt": "p"},
        "C:/ws",
        conversation_id=conv,
    )
    agent = await get_agent(result["agent_id"])
    assert agent["enabled"] == 1
    assert json.loads(agent["schedule_spec"]) == {"minutes": 60}
    assert agent["next_fire_at"]  # never immediate
    sched_mod.stop_scheduler()


async def test_agent_chat_create_clamps_minutes_through_normalize_schedule():
    """The 5-minute floor (#1315's verified fact: normalize_schedule
    clamps a minutes:2 spec) - the helper rides the same clamp."""
    conv = await create_conversation("plain chat", workspace="C:/ws")
    result = await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "fast", "prompt": "p", "minutes": 2},
        "C:/ws",
        conversation_id=conv,
    )
    agent = await get_agent(result["agent_id"])
    assert json.loads(agent["schedule_spec"]) == {
        "minutes": sched_mod.MIN_INTERVAL_MINUTES
    }
    sched_mod.stop_scheduler()


async def test_agent_chat_create_uses_the_calling_conversations_workspace():
    """grill default 4: the helper acts ONLY in the calling conversation's
    workspace - the chat's own normalized workspace rides through, never
    a caller-supplied path (the schema has no workspace field at all)."""
    conv = await create_conversation("plain chat", workspace="C:/callers-ws")
    result = await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "scoped", "prompt": "p"},
        "C:/OTHER",  # the dispatch workspace - must NOT decide the pin
        conversation_id=conv,
    )
    agent = await get_agent(result["agent_id"])
    assert agent["workspace"] == "C:/callers-ws"
    sched_mod.stop_scheduler()


async def test_agent_chat_create_requires_name_and_prompt():
    conv = await create_conversation("plain chat", workspace="C:/ws")
    for args in (
        {"action": "create", "prompt": "p"},
        {"action": "create", "name": "x"},
    ):
        result = await execute_tool(
            AGENT_CHAT_TOOL, args, "C:/ws", conversation_id=conv
        )
        assert "error" in result


async def test_agent_chat_list_is_scoped_to_the_workspace():
    ws_a = "C:/ws-a"
    ws_b = "C:/ws-b"
    conv_a = await create_conversation("a", workspace=ws_a)
    conv_b = await create_conversation("b", workspace=ws_b)
    await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "in-a", "prompt": "p"},
        ws_a, conversation_id=conv_a,
    )
    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "list"}, ws_b, conversation_id=conv_b
    )
    names = [a["name"] for a in result["agents"]]
    assert "in-a" not in names
    sched_mod.stop_scheduler()


async def test_agent_chat_list_default_chat_sees_only_default_workspace():
    """#1321 review: a Default chat (workspace=None) previously listed
    EVERY workspace's agents (list_agents(None) drops the filter). The
    Default pseudo-workspace on the agents row is ''."""
    default_conv = await create_conversation("default chat")
    ws_conv = await create_conversation("ws chat", workspace="C:/ws-x")
    await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "in-default", "prompt": "p"},
        None, conversation_id=default_conv,
    )
    await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "in-ws-x", "prompt": "p"},
        "C:/ws-x", conversation_id=ws_conv,
    )
    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "list"}, None, conversation_id=default_conv
    )
    names = [a["name"] for a in result["agents"]]
    assert "in-default" in names
    assert "in-ws-x" not in names
    sched_mod.stop_scheduler()


async def test_agent_chat_disable_refuses_cross_workspace_agent():
    """#1321 review (ruling 4): disable is workspace-bound - get_agent
    searches globally, so a caller in workspace A must not park an agent
    in workspace B. NULL/empty normalize to the same Default workspace."""
    ws_conv = await create_conversation("ws chat", workspace="C:/ws-a")
    default_conv = await create_conversation("default chat")
    created = await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "in-ws-a", "prompt": "p"},
        "C:/ws-a", conversation_id=ws_conv,
    )
    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "disable", "agent_id": created["agent_id"]},
        None, conversation_id=default_conv,
    )
    assert "error" in result
    agent = await get_agent(created["agent_id"])
    assert agent["enabled"] == 1  # untouched
    # Same-workspace disable still works (the check binds, it does not block).
    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "disable", "agent_id": created["agent_id"]},
        "C:/ws-a", conversation_id=ws_conv,
    )
    assert result["ok"] is True
    sched_mod.stop_scheduler()


async def test_agent_chat_disable_parks_and_cancels_timers():
    """disable exists so a session can stand its helper down without raw
    SQL: pending timers cancel, the row parks, the chat stays."""
    conv = await create_conversation("plain chat", workspace="C:/ws")
    created = await execute_tool(
        AGENT_CHAT_TOOL,
        {"action": "create", "name": "standdown", "prompt": "p"},
        "C:/ws", conversation_id=conv,
    )
    agent_id = created["agent_id"]
    fire = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    await add_timer(agent_id, agent_id, fire, "pick up")
    assert len(await list_pending_timers(agent_id)) == 1

    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "disable", "agent_id": agent_id},
        "C:/ws", conversation_id=conv,
    )
    assert result["ok"] is True
    assert result["timers_cancelled"] == 1
    agent = await get_agent(agent_id)
    assert agent["enabled"] == 0
    assert await list_pending_timers(agent_id) == []
    # The chat stays (the user can still read the transcript).
    assert await get_conversation_meta(created["conversation_id"]) is not None
    sched_mod.stop_scheduler()


async def test_agent_chat_unknown_action_and_missing_context():
    conv = await create_conversation("plain chat", workspace="C:/ws")
    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "promote"}, "C:/ws", conversation_id=conv
    )
    assert "error" in result and "create, list, or disable" in result["error"]
    result = await execute_tool(AGENT_CHAT_TOOL, {"action": "list"}, "C:/ws")
    assert "error" in result  # no conversation context


# ------------------------------------------------------- refusal remediation


async def test_timer_refusal_names_the_helper_and_what_to_pass():
    """grill default 6: the refusal names the remediation tool and exactly
    what to pass; no side effects, never auto-creates."""
    conv = await create_conversation("plain chat", workspace="C:/ws")
    result = await execute_tool(
        SET_FOLLOWUP_TOOL, {"minutes": 10, "note": "n"}, "C:/ws",
        conversation_id=conv,
    )
    assert "error" in result
    assert "agent_chat" in result["error"]
    assert "action='create'" in result["error"]
    # No side effects: no agent, no timer.
    assert await get_agent_for_conversation(conv) is None


async def test_all_agent_scoped_refusals_carry_the_remediation():
    conv = await create_conversation("plain chat", workspace="C:/ws")
    for name, args in (
        (SET_FOLLOWUP_TOOL, {"minutes": 10, "note": "n"}),
        (CANCEL_TIMER_TOOL, {"id": 1}),
        ("set_goal", {"goal": "x"}),
        ("complete_goal", {}),
    ):
        result = await execute_tool(name, args, "C:/ws", conversation_id=conv)
        assert "error" in result, name
        assert "agent_chat" in result["error"], name


# ------------------------------------------------------- schema-side gating


def _tools_line(prompt: str) -> str:
    """The 'You have tools:' line - the advertisement the gate governs.
    (Other prompt sections may legitimately MENTION a withheld tool, e.g.
    the sub-agents index's exclusion note; the gate is about the tool
    list, the #181 drift discipline's scope.)"""
    for ln in prompt.splitlines():
        if ln.startswith("You have tools: "):
            return ln
    raise AssertionError("no 'You have tools:' line")


def test_plain_chat_prose_never_names_the_agent_scoped_tools():
    line = _tools_line(loop._default_system_prompt("C:/ws"))
    for name in AGENT_SCOPED_TOOL_NAMES:
        assert name not in line, name
    # The helper IS named (it is how a plain chat gets an agent).
    assert "agent_chat" in line


def test_pinned_chat_prose_names_the_agent_scoped_tools():
    line = _tools_line(loop._default_system_prompt("C:/ws", pinned_agent=True))
    for name in AGENT_SCOPED_TOOL_NAMES:
        assert name in line, name


def test_agent_scoped_set_is_exactly_the_timer_and_goal_tools():
    assert AGENT_SCOPED_TOOL_NAMES == frozenset(
        set(tools.TIMER_TOOLS) | set(GOAL_TOOLS)
    )


async def test_turn_build_gate_withholds_for_unpinned_and_keeps_for_pinned(
    tmp_path,
):
    """The turn-build site's gate (loop.py): the resolved pin state decides
    whether the timer/goal schemas ride the turn's tool set."""
    ws = str(tmp_path / "ws")
    plain = await create_conversation("plain", workspace=ws)
    pinned_conv = await create_conversation(
        "pinned", workspace=ws, chat_type="agent"
    )
    await create_agent(
        make_agent(conversation_id=pinned_conv, name="pinned-agent")
    )

    # The gate is the same computation the turn-build site runs.
    assert await conversation_has_pinned_agent(plain) is False
    assert await conversation_has_pinned_agent(pinned_conv) is True

    # Schema-set withholding, exactly as loop.py does it:
    schemas = get_schemas(workspace=ws)
    withheld_plain = [
        s for s in schemas
        if s["function"]["name"] not in AGENT_SCOPED_TOOL_NAMES
    ]
    assert not (
        {s["function"]["name"] for s in withheld_plain} & AGENT_SCOPED_TOOL_NAMES
    )
    # A pinned turn keeps them (no withholding branch runs).
    assert {s["function"]["name"] for s in schemas} & AGENT_SCOPED_TOOL_NAMES


async def test_delegated_schema_set_never_carries_agent_scoped_tools():
    """#1321 round-2 review: the delegated dispatcher forwards the PARENT's
    conversation_id, so the timer executors' pin/workspace checks resolve
    against the parent - a delegate of a pinned parent could mint a timer
    on the parent's authority. The delegated schema set (_resolve_tools,
    the gate the sub-agent runner builds its tool set from) carries NONE
    of the agent-scoped tools, regardless of the parent's pin or v1
    profile (the goals were always-excluded since #1265; the timers were
    withheld on v1 fires only since #1319 - this closes the non-v1 leg)."""
    from backend.agent import subagents

    defn = subagents.AgentDef(name="x", description="", body="", tools=None)
    for v1 in (False, True):
        names = {
            s["function"]["name"]
            for s in subagents._resolve_tools(
                defn, workspace=None, v1_fixed_profile=v1
            )
        }
        leaked = names & set(AGENT_SCOPED_TOOL_NAMES)
        assert not leaked, (v1, sorted(leaked))


# ------------------------------------------------------- frozen head pin gate


async def test_frozen_head_carries_the_pin_gate():
    """#1315: the freeze is valid only for the pin state it was made
    under - a pin landing after the freeze refreezes (the read-site gate)."""
    conv = await create_conversation("plain", workspace="C:/ws")
    await update_conversation(
        conv,
        frozen_system_prompt="head bytes",
        frozen_system_prompt_ws="C:/ws",
        frozen_voice_gate="0",
        frozen_pinned_agent="0",
    )
    # frozen_pinned_agent is a WIDE column (#1116's meta projection
    # deliberately excludes it) - the read site is get_conversation.
    meta = await get_conversation(conv)
    assert meta.get("frozen_pinned_agent") == "0"

    # Pin lands: the gate must now mismatch ("0" != "1") -> refreeze.
    await create_agent(make_agent(conversation_id=conv, name="late-pin"))
    assert await conversation_has_pinned_agent(conv) is True

    fresh = await get_conversation(conv)
    # #1321 review: the read-site gate does NOT coalesce NULL to "0" -
    # an unstamped (pre-#1315) freeze never matches either pin state and
    # refreezes once.
    assert fresh.get("frozen_pinned_agent") == "0"
    gate = fresh.get("frozen_pinned_agent") == (
        "1" if await conversation_has_pinned_agent(conv) else "0"
    )
    assert gate is False  # stale freeze -> the loop refreezes


async def test_frozen_head_null_stamp_refreezes_once():
    """#1321 review: a pre-#1315 freeze carries frozen_pinned_agent=NULL
    (the migration added the column without backfilling). The old gate
    coalesced NULL to "0" and replayed such a head for an unpinned chat -
    its bytes advertise timer tools the schema gate now hides. The gate
    must NOT coalesce: NULL never matches, so the head refreezes once."""
    conv = await create_conversation("legacy", workspace="C:/ws")
    await update_conversation(
        conv,
        frozen_system_prompt="old head bytes",
        frozen_system_prompt_ws="C:/ws",
        frozen_voice_gate="0",
        # frozen_pinned_agent left NULL (pre-#1315 row)
    )
    fresh = await get_conversation(conv)
    assert fresh.get("frozen_pinned_agent") is None
    gate = fresh.get("frozen_pinned_agent") == (
        "1" if await conversation_has_pinned_agent(conv) else "0"
    )
    assert gate is False  # unstamped freeze -> refreeze, even unpinned


async def test_api_agents_add_qualifies_a_bare_model_on_both_rows(
    monkeypatch, tmp_path
):
    """#132 rides the refactor: a bare model id is qualified on BOTH the
    agent row and the pinned chat row (create_agent_pair's contract).
    qualify_model_scope resolves the active provider from the config, so
    the config path is redirected and an active provider is written."""
    from backend.agent import config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.json")
    config_mod.CONFIG_PATH.write_text(
        json.dumps({
            "active_provider": "groq",
            "providers": {"groq": {"model": "llama-3.3-70b"}},
        }),
        encoding="utf-8",
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/agents",
                json={
                    "name": "bare-model",
                    "prompt": "p",
                    "workspace": "",
                    "model": "llama-3.3-70b",
                    "enabled": False,
                },
            )
        assert resp.status_code == 200, resp.text
        agent = await get_agent(resp.json()["id"])
        conv = await get_conversation(agent["conversation_id"])
        assert agent["model"] == "groq::llama-3.3-70b"
        assert conv["model"] == "groq::llama-3.3-70b"
    finally:
        sched_mod.stop_scheduler()


async def test_create_agent_pair_qualifies_bare_model_itself(
    monkeypatch, tmp_path
):
    """#1321 review: create_agent_pair qualifies a bare model/subagent_model
    scope ITSELF (the helper is the write-path invariant point - a future
    caller passing a bare id gets a complete scope on BOTH rows, not only
    the conversation's subagent_model)."""
    from backend.agent import config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.json")
    config_mod.CONFIG_PATH.write_text(
        json.dumps({
            "active_provider": "groq",
            "providers": {"groq": {"model": "llama-3.3-70b"}},
        }),
        encoding="utf-8",
    )
    try:
        record = await create_agent_pair(
            {
                "id": "qual123456",
                "workspace": "",
                "name": "bare",
                "prompt": "p",
                "schedule_type": "interval",
                "schedule_spec": json.dumps({"minutes": 60}),
                "model": "llama-3.3-70b",
                "effort": "",
                "subagent_model": "llama-3.3-70b",
                "notify_on_success": 0,
                "enabled": 0,
                "next_fire_at": None,
            },
            title="bare",
        )
        conv = await get_conversation(record["conversation_id"])
        assert record["model"] == "groq::llama-3.3-70b"
        assert record["subagent_model"] == "groq::llama-3.3-70b"
        assert conv["model"] == "groq::llama-3.3-70b"
        assert conv["subagent_model"] == "groq::llama-3.3-70b"
    finally:
        sched_mod.stop_scheduler()


async def test_conversation_has_pinned_agent_none_and_unpinned():
    assert await conversation_has_pinned_agent(None) is False
    conv = await create_conversation("unpinned", workspace="C:/ws")
    # A row that exists but has no agent: False (not an error).
    assert await conversation_has_pinned_agent(conv) is False