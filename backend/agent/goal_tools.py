"""#1265: the goal tools (set_goal / complete_goal) + goal-mode cancellation.

Follows the #1262 timer-tool pattern exactly: pure backend state on the
SQLite agents row, schemas ride TOOLS_SCHEMA unconditionally (no
OS/remote gating), the creator is resolved from the CALLING conversation's
pinned agent (get_agent_for_conversation), and the harness injects
conversation_id at the dispatch funnel.

Decision map (#1265 grill round):
- decision 4: BOTH writers - the editor (PATCH /api/agents) and the agent
  (set_goal) write the goal text.
- decision 5: completion is a SEPARATE tool (complete_goal); it marks
  goal_completed and the agent STAYS scheduled - completed fires are
  cheap no-op reports until a new goal is set. No auto-pause.
- decision 6: editing, clearing, or completing the goal cancels the
  agent's pending timers (#1262) with a transcript note. Parked questions
  (#1263) join the same hook when that surface lands; until then the
  hook is timers-only.
"""
SET_GOAL_TOOL = "set_goal"
COMPLETE_GOAL_TOOL = "complete_goal"

GOAL_TOOLS = (SET_GOAL_TOOL, COMPLETE_GOAL_TOOL)

SET_GOAL_SCHEMA = {
    "type": "function",
    "function": {
        "name": SET_GOAL_TOOL,
        "description": (
            "Set or replace your agent row's durable goal - the owner- or "
            "agent-set intent every scheduled fire reads in its Goal mode "
            "block. Empty text clears the goal (goal mode turns off). "
            "Changing or clearing the goal resets its completion flag and "
            "cancels your pending follow-up timers with a transcript note - "
            "nothing fires against changed work. Takes no other effect: "
            "progress is the session todo list (TodoWrite)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": (
                        "The goal text. '' (or whitespace-only) clears the "
                        "goal. Capped at 2000 characters."
                    ),
                },
            },
            "required": ["goal"],
        },
    },
}

COMPLETE_GOAL_SCHEMA = {
    "type": "function",
    "function": {
        "name": COMPLETE_GOAL_TOOL,
        "description": (
            "Mark your agent row's current goal completed. You stay "
            "scheduled: completed fires become cheap no-op reports until a "
            "new goal is set (set_goal). Completion also cancels your "
            "pending follow-up timers with a transcript note - nothing "
            "fires against finished work. Takes no arguments."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}

GOAL_SCHEMAS = [SET_GOAL_SCHEMA, COMPLETE_GOAL_SCHEMA]


GOAL_MAX_CHARS = 2000


async def _note_goal_change_cancels(agent_id: str, reason: str) -> None:
    """Decision 6: cancel the agent's pending timers and note it on the
    agent's transcript. Best-effort - a note that cannot land never blocks
    the cancel (same posture as scheduler._note_target_gone).

    Parked questions (#1263) join this hook when that surface lands; the
    hook exists now so the cancellation point is single and the addition
    is one call.
    """
    from backend.db import database

    cancelled = await database.cancel_timers_for_agents([agent_id])
    if not cancelled:
        return
    conv_id = 0
    agent = await database.get_agent(agent_id)
    if agent:
        conv_id = agent.get("conversation_id") or 0
    if not conv_id:
        return
    try:
        from backend.db.database import add_message

        await add_message(
            conv_id, "user",
            f"[goal {reason}: {cancelled} pending follow-up timer(s) were "
            "cancelled. Nothing fires against changed or finished goal "
            "work. No action needed.]",
            meta={"agent_prompt": True},
        )
    except Exception:  # noqa: BLE001 - the note is best-effort
        import logging

        logging.getLogger("yaah.agent").exception(
            "could not note goal-change cancels for %s", agent_id
        )


async def _goal_agent(conversation_id: int | None) -> dict | None:
    """The agent the calling conversation belongs to, or None (an
    interactive chat has no agent - goal tools are the agent's surface).
    Same resolution as the timer tools (#1262); imported lazily because
    tools.py registers this module's executors at import time."""
    if conversation_id is None:
        return None
    from backend.db import database

    return await database.get_agent_for_conversation(conversation_id)


async def _set_goal_executor(
    workspace: str, conversation_id: int | None = None, **arguments
) -> dict:
    from backend.db import database

    agent = await _goal_agent(conversation_id)
    if agent is None:
        return {
            "error": (
                "set_goal is an agent tool: it needs a scheduled agent's "
                "conversation. This chat has no pinned agent."
            )
        }
    goal = arguments.get("goal")
    if not isinstance(goal, str):
        return {"error": "set_goal needs a string 'goal' argument."}
    goal = goal.strip()
    if len(goal) > GOAL_MAX_CHARS:
        goal = goal[:GOAL_MAX_CHARS]
    old_goal = agent.get("goal") or ""
    await database.update_agent(agent["id"], {"goal": goal})
    changed = goal != old_goal
    note = ""
    if changed and (goal or old_goal):
        # Decision 6: a changed or cleared goal cancels pending timers.
        # A no-op set (same text) cancels nothing; so does a first set
        # onto an already-empty goal (nothing was pending against it).
        await _note_goal_change_cancels(
            agent["id"], "cleared" if not goal else "edited"
        )
        note = " The goal change cancelled any pending follow-up timers."
    return {
        "goal": goal,
        "goal_mode_active": bool(goal),
        "changed": changed,
        "note": note,
    }


async def _complete_goal_executor(
    workspace: str, conversation_id: int | None = None, **arguments
) -> dict:
    from backend.db import database

    agent = await _goal_agent(conversation_id)
    if agent is None:
        return {
            "error": (
                "complete_goal is an agent tool: it needs a scheduled "
                "agent's conversation. This chat has no pinned agent."
            )
        }
    checked_goal = (agent.get("goal") or "")
    if not checked_goal.strip():
        return {
            "error": (
                "No goal to complete: the agent's goal is empty. Set one "
                "with set_goal first."
            )
        }
    # #1291 review (Minor): complete ONLY the goal this call checked. The
    # owner PATCH can write a replacement goal between the read above and
    # this write (update_agent updates by agent id only); a conditional
    # write refuses the stale completion instead of marking the
    # replacement goal done. enabled is never touched here.
    if not await database.complete_goal_if_unchanged(
        agent["id"], checked_goal
    ):
        return {
            "error": (
                "The goal changed while you were checking it (the owner "
                "replaced it). Read the new goal and complete THAT one - "
                "nothing was marked completed."
            )
        }
    # Decision 6: completion cancels pending timers with a transcript note.
    await _note_goal_change_cancels(agent["id"], "completed")
    return {
        "goal": checked_goal,
        "goal_completed": True,
        "note": (
            "Goal marked completed. You stay scheduled; completed fires "
            "are cheap no-op reports until a new goal is set."
        ),
    }


GOAL_EXECUTORS = {
    SET_GOAL_TOOL: _set_goal_executor,
    COMPLETE_GOAL_TOOL: _complete_goal_executor,
}
