"""Sub-agent framework: registry, definitions, and the nested runner.

A sub-agent is a nested agent loop with its own fresh context. The parent
model delegates work by calling the ``spawn_agent`` tool; the sub-agent's
final message returns as the tool result, so the parent's context only
ever holds the summary, never the sub-agent's intermediate tool calls.

Registry model (mirrors the skills system):
  - two built-ins: ``general-purpose`` (full tools) and ``explore``
    (read-only research; shell for read-only commands only);
  - user-defined agents as markdown files under ~/.yaah/agents/ with
    YAML frontmatter (name, description, tools, disallowedTools,
    maxTurns, model) and the body as the system prompt.

Execution contract (v1):
  - foreground only: every spawn_agent call in one parent turn runs in
    parallel (capped) and the parent blocks until all finish;
  - no nesting: a sub-agent cannot spawn sub-agents;
  - no ask_user: a sub-agent must decide for itself and report the
    assumption in its final message;
  - parent cancellation cancels children; a child failure returns a
    structured error result and never kills the parent's turn.
"""
import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from backend.agent import model_client
from backend.agent.config import load_config
from backend.agent import skills as skill_registry
from backend.agent.imagedata import load_data_url
from backend.db.database import add_conversation_cost
import yaml
from backend.agent.tools import (
    MEMORY_TOOLS,
    execute_tool,
    get_schemas,
    memory_workspace_for,
    workspace_root,
)

log = logging.getLogger(__name__)

# #1383: memoised own-task shelf selections for sub-agents whose spawn
# prompt differs from the parent's task text. Keyed (memory workspace,
# task prompt); value is the selection list or None (selector failed -
# the inherited shelf renders). Process-lifetime: a sub's own-task
# selection is a per-task judgment, not durable state.
_SUB_SHELF_CACHE: dict = {}

# ------------------------------------------------------------------ registry

AGENTS_DIR = Path(
    os.environ.get("YAAH_AGENTS_PATH") or Path.home() / ".yaah" / "agents"
)

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)

DEFAULT_MAX_TURNS = 50
MAX_AGENTS = 100
# Simultaneous sub-agents per parent turn. Foreground-parallel means the
# parent is blocked while these run; 4 keeps a runaway fan-out from
# monopolizing the model endpoint while still covering real partitions.
MAX_CONCURRENT = 4
# A sub-agent's final message becomes the parent's tool result, so it is
# clipped by the same budget as any other tool output.
MAX_RESULT_CHARS = 20_000
MAX_TRANSCRIPT_CHARS = 200_000
# Surfaced on the sub-agent result (the chip renders the note) when
# the #428 reactive image-rejection retry fired (#974).
IMAGE_RETRY_RESULT_NOTE = (
    "provider rejected image input; retried once text-only with the "
    "file paths intact"
)
# When the parent turn dies mid-batch (Stop aborted the stream, client
# disconnected), the batch gets this many seconds to shut down via the
# cancel event and return partial results before it is hard-cancelled.
SPAWN_GRACE_SECONDS = 10.0
# A sub-agent's model call is expected to emit its first response byte
# (text/thinking/tool_call) within this window. A provider that accepts the
# connection and then hangs (llama.cpp with a dead single slot, issue #550)
# would otherwise keep the sub silent for up to CHAT_READ_TIMEOUT (3600s)
# while the parent blocks on the batch with no stage visibility. This is a
# UI-liveness guard, not a correctness one: a slow-but-live provider that
# emits its first byte WITHIN the window completes normally; a sub that
# sends nothing within the window is surfaced as hung. A sub that makes NO
# model call at all is exempt (the watchdog only starts when a call does).
SUB_AGENT_NO_FIRST_BYTE_TIMEOUT = 60.0


@dataclass
class AgentDef:
    name: str
    description: str
    body: str
    tools: list[str] | None = None          # None = inherit all
    disallowed_tools: list[str] = field(default_factory=list)
    max_turns: int = DEFAULT_MAX_TURNS
    builtin: bool = False
    # True when the definition came bundled inside a skill folder
    # (skill-shipped agents; see scan_skill_agents).
    from_skill: bool = False
    # True for agents whose shell access is inspection-only (explore):
    # swaps the shared git-commit guideline for a read-only-command rule.
    read_only: bool = False


# Skill-shipped definitions may name tools in another harness's dialect
# (the Agent Skills ecosystem: Claude's Read/Glob/Grep, etc.). Translate
# known names at parse time; keys are lowercase, values are YAAH's
# canonical tool names (a tuple when one dialect tool splits into two —
# Claude's Write covers both create_file and write_file). Unmapped names
# are dropped, and an allowlist that translates to nothing degrades to
# inherit-all — a dialect miss must leave the agent capable (inherit)
# rather than dead (empty toolset).
_TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    # YAAH's own canonical names pass through unchanged
    "read_file": ("read_file",),
    "write_file": ("write_file",),
    "create_file": ("create_file",),
    "edit_file": ("edit_file",),
    "search_files": ("search_files",),
    # #1353/#1428 review: the workspace symbol map is a canonical name -
    # without this entry a custom agent's `tools: [workspace_map, ...]`
    # allowlist silently drops it and `disallowedTools` discards it.
    "workspace_map": ("workspace_map",),
    "bash": ("bash",),
    "powershell": ("powershell",),
    "web_fetch": ("web_fetch",),
    "web_search": ("web_search",),
    "view_image": ("view_image",),
    "load_skill": ("load_skill",),
    "todowrite": ("TodoWrite",),
    "todoread": ("TodoRead",),
    # other harnesses' dialects (Claude Code / Agent Skills ecosystem).
    # Claude's Read both reads text files AND renders local images; in
    # YAAH those are two tools, so `read` maps to both — without
    # view_image an image-reviewing agent (impeccable's motion reviewer)
    # receives its PNG evidence as decoded-text garbage. view_image also
    # accepts http URLs (an overgrant vs Claude's local-only Read);
    # accepted because the defs' bodies already forbid page/browser use
    # and there is no local-only image tool to map to instead.
    "read": ("read_file", "view_image"),
    "glob": ("search_files",),
    "grep": ("search_files",),
    "write": ("write_file", "create_file"),
    "edit": ("edit_file",),
    "notebookedit": ("edit_file",),
    "webfetch": ("web_fetch",),
    "websearch": ("web_search",),
}


def _translate_tools(names: list[str]) -> list[str]:
    """Map harness-dialect tool names to YAAH's (case-insensitive);
    drop anything unmapped. Order preserved, duplicates removed."""
    out: list[str] = []
    for n in names:
        for mapped in _TOOL_ALIASES.get(n.strip().lower(), ()):
            if mapped not in out:
                out.append(mapped)
    return out


# Tool sets for the built-ins. Sub-agents never get ask_user (they cannot
# block on the user) or spawn_agent (no nesting).
_ALWAYS_EXCLUDED = {
    "ask_user", "ask_round", "spawn_agent", "search_conversation_history",
    # Image generation is a main-chat capability: the parent generates and
    # hands files down, keeping one generation queue on the sd-server.
    "generate_image",
    "edit_image",
    "upscale_image",
    # #1333: the peer-note channel is parent-chat-only in v1 (the body's
    # cut: sub-agents are short-lived and parent-pinned; a note from a
    # sub would need a whole attribution story of its own).
    "list_peers",
    "send_note",
    # #1334: run-end watches are parent-chat-only in v1 - a sub-agent
    # ends with its parent's tool result (the parent already knows when
    # it finishes), so a watch from a sub has nothing to subscribe to.
    "watch_run",
    # #1462: the shared board is parent-chat/scheduled-surface in v0 - a
    # sub posts through its parent (the parent's one-post-per-run cap and
    # its chat title are the attribution; a sub would need its own story).
    "read_board",
    "post_board",
    # #1366: no sub-agent briefs - the body's v1 cut. One brief per chat,
    # written by the parent chat itself; a sub's work state belongs in the
    # parent's brief, not in a brief of its own.
    "write_handoff_brief",
    "read_handoff_brief",
    # #1366 review: the rescue listing rides the same v1 cut.
    "list_handoff_briefs",
}

_EXPLORE_TOOLS = {
    "read_file", "search_files", "web_search", "web_fetch", "view_image",
    "load_skill",
    # #1428 review: the map is a deterministic static read - explore gets
    # the tool the parity rule says every surface gets.
    "workspace_map",
    # The shell stays in explore's set: read-only research routinely needs
    # `git diff` / `git show` / `git log` against refs the working tree
    # does not contain (a PR branch reviewed without checking it out).
    # Mirrors Claude Code's built-in Explore (Bash included; Write/Edit/
    # NotebookEdit denied). The write tools stay out, and the body below
    # constrains shell use to read-only commands.
    # powershell IS listed (Windows explore subs should hold the native
    # shell, like general-purpose). It is a host-conditional schema
    # (Windows targets only), so the #174 executable-names guard must
    # treat it as host-conditional -- otherwise the guard fails on a
    # Linux CI host. See test_explore_allowlist_names_are_executable.
    "bash", "powershell",
}


def _exclusion_clause() -> str:
    """The index description is generated from the SAME sets the
    runtime enforces (#189/SYN-23), so prose and enforcement cannot
    drift apart again."""
    excluded = sorted(_ALWAYS_EXCLUDED)
    return "all tools except: " + ", ".join(excluded)


def _builtin_general_purpose() -> AgentDef:
    return AgentDef(
        name="general-purpose",
        description=(
            "The default sub-agent for broad tasks: implement a small "
            "feature, fix a clear issue, run verification commands, or "
            "carry a self-contained piece of work forward in isolation. "
            "Has access to " + _exclusion_clause() + "."
        ),
        body=(
            "You are a focused sub-agent working inside a larger task. "
            "Complete the delegated work independently: explore what you "
            "need, make the changes, verify them, and report a concise "
            "final summary. When a fact about external software matters "
            "(library/API behavior, error messages, config formats, "
            "versions), prefer a quick web_search over inferring it from "
            "code alone; private code, local state, and secrets are not "
            "on the internet."
        ),
        builtin=True,
    )


def _builtin_explore() -> AgentDef:
    return AgentDef(
        name="explore",
        description=(
            "Read-only codebase research specialist: broad code search, "
            "call-chain investigation, architecture discovery, and "
            "evidence gathering. Has shell access for read-only commands "
            "(git diff/log/show, status checks) but cannot create, "
            "modify, move, or delete files. Prefer this over "
            "general-purpose when the task only needs reading and "
            "analysis."
        ),
        body=(
            "You are a read-only research sub-agent. Investigate the "
            "codebase or web thoroughly and report findings with file "
            "paths and line references as evidence. You cannot and must "
            "not modify anything: use the shell (bash/powershell) only "
            "for read-only commands such as git diff, git log, git show, "
            "and status checks - never commands that write files, change "
            "git state (checkout, commit, push), or alter the system. "
            "For questions about external software (library/API "
            "behavior, error messages, config formats, versions), "
            "search the web (web_search/web_fetch) before concluding "
            "from code alone; private code, local state, and secrets "
            "are not on the internet."
        ),
        tools=sorted(_EXPLORE_TOOLS),
        builtin=True,
        read_only=True,
    )


_BUILTINS: dict[str, AgentDef] = {
    d.name: d for d in (_builtin_general_purpose(), _builtin_explore())
}

# name -> AgentDef; rebuilt by scan_agents(), read by everything else.
_agents: dict[str, AgentDef] = {}
_scanned = False



def parse_agent_md(path: Path) -> AgentDef | None:
    """Parse one agent definition file. Returns None when the file is not
    a valid definition (missing/blank name) so a broken file never breaks
    the whole scan."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None

    m = _FRONTMATTER_RE.match(text)
    meta: dict = {}
    body = text
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
        except Exception:  # noqa: BLE001 — bad YAML: definition is unusable
            return None
        if isinstance(loaded, dict):
            meta = loaded
        body = text[m.end():]

    name = str(meta.get("name") or "").strip()
    if not name:
        return None
    try:
        max_turns = int(meta.get("maxTurns") or DEFAULT_MAX_TURNS)
    except (TypeError, ValueError):
        max_turns = DEFAULT_MAX_TURNS
    max_turns = max(1, min(max_turns, 500))

    def _str_list(v) -> list[str]:
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        if isinstance(v, list):
            return [str(p).strip() for p in v if str(p).strip()]
        return []

    return AgentDef(
        name=name,
        description=str(meta.get("description") or "").strip(),
        body=body.strip(),
        tools=_translated_tools_or_none(_str_list(meta.get("tools"))),
        disallowed_tools=_translate_tools(_str_list(meta.get("disallowedTools"))),
        max_turns=max_turns,
    )


def _translated_tools_or_none(names: list[str]) -> list[str] | None:
    """Translate a definition's tools list; an empty RESULT (no names, or
    none surviving translation) becomes None = inherit all, so dialect
    misses degrade to capable rather than to a dead empty toolset."""
    translated = _translate_tools(names)
    return translated or None


def scan_agents() -> dict[str, AgentDef]:
    """Rescan AGENTS_DIR plus every skill's shipped agents/ folder and
    replace the cache. Idempotent; never raises.

    Precedence when the same name appears in multiple sources:
    built-ins > skill-shipped > user files. A skill's definition wins
    over a same-name user override (skill upgrades re-tune behavior),
    mirroring how skill seeding leaves an existing install alone but a
    bundled skill always describes its own agents.
    """
    global _agents, _scanned
    user: dict[str, AgentDef] = {}
    if AGENTS_DIR.is_dir():
        try:
            entries = sorted(AGENTS_DIR.iterdir())
        except OSError:
            entries = []
        for child in entries[: MAX_AGENTS * 4]:
            if len(user) >= MAX_AGENTS:
                break
            if child.is_file() and child.suffix == ".md":
                agent = parse_agent_md(child)
                if agent is not None and agent.name not in _BUILTINS:
                    agent.from_skill = False
                    user[agent.name] = agent
    skill_agents = _scan_skill_agents()
    found: dict[str, AgentDef] = dict(user)
    found.update(skill_agents)  # skill defs beat user files
    _agents = found
    _scanned = True
    return found


def _scan_skill_agents() -> dict[str, AgentDef]:
    """Agent definitions shipped INSIDE skill folders: any registered
    skill directory may carry an agents/ subdir of .md defs (the same
    convention upstream harnesses and impeccable's own Codex layout
    use). Registered under the definition's own name, so the skill's
    spawn instructions ("spawn the shipped impeccable-motion-reviewer")
    resolve without prefixing. Built-ins are never shadowed; per-source
    files, later-sorted skill dirs win within the skill tier."""
    found: dict[str, AgentDef] = {}
    for skill in sorted(skill_registry.list_skills(), key=lambda s: s["path"]):
        base = Path(skill["path"])
        # The registry's path field points at the skill's SKILL.md file;
        # defs live in the skill FOLDER's agents/ subdir.
        if base.is_file() or base.suffix == ".md":
            base = base.parent
        agents_dir = base / "agents"
        if not agents_dir.is_dir():
            continue
        try:
            entries = sorted(agents_dir.iterdir())
        except OSError:
            continue
        for child in entries:
            if len(found) >= MAX_AGENTS:
                return found
            if child.is_file() and child.suffix == ".md":
                agent = parse_agent_md(child)
                if agent is not None and agent.name not in _BUILTINS:
                    agent.from_skill = True
                    found[agent.name] = agent
    return found


def ensure_scanned() -> dict[str, AgentDef]:
    if not _scanned:
        scan_agents()
    return _agents


def list_agents() -> list[dict]:
    """All agent definitions for the UI / system-prompt index."""
    ensure_scanned()
    out = [
        {
            "name": d.name,
            "description": d.description,
            "tools": d.tools,
            "disallowed_tools": d.disallowed_tools,
            "max_turns": d.max_turns,
            "builtin": d.builtin,
        }
        for d in _BUILTINS.values()
    ]
    out += [
        {
            "name": d.name,
            "description": d.description,
            "tools": d.tools,
            "disallowed_tools": d.disallowed_tools,
            "max_turns": d.max_turns,
            "builtin": False,
        }
        for d in sorted(_agents.values(), key=lambda d: d.name.lower())
    ]
    return out


def get_agent_def(name: str) -> AgentDef | None:
    ensure_scanned()
    return _BUILTINS.get(name) or _agents.get(name)


def index_for_prompt() -> str:
    """The <available_subagents> block for the parent's system prompt.
    Empty string when only the built-ins exist (they are always present,
    so the block is never empty — but kept as a function for symmetry)."""
    lines = [
        "Sub-agents available (delegate with the spawn_agent tool):",
    ]
    for d in list_agents():
        desc = " ".join(d["description"].split())
        lines.append(f"- {d['name']}: {desc}")
    from backend.agent.tools import DELEGATION_POLICY
    lines.append(
        "Delegate proactively: when a chunk of work is self-contained — "
        "a sweep over many files, independent research threads, broad "
        "exploration that would eat this conversation's context — prefer "
        "spawning a sub-agent over doing it inline. "
        # #181: the policy core is the single DELEGATION_POLICY constant,
        # shared with the spawn_agent schema and help docs.
        + DELEGATION_POLICY
        + " Announce each delegation in one line before the calls, and "
        "summarize what came back when the results arrive. Write each "
        "sub-agent prompt fully self-contained (it sees nothing else "
        "from this conversation — include paths, constraints, and "
        "exactly what to report back), and don't fragment one small "
        "edit into delegation."
    )
    return "\n".join(lines)


# ------------------------------------------------------------------ runner


def _resolve_tools(defn: AgentDef, workspace: str | None = None,
                   scheduled: bool = False) -> list[dict]:
    """Tool schemas for a sub-agent: built-ins minus always-excluded and
    computer-use, then the definition's allow/deny lists applied.

    #188: the workspace is threaded through so schemas resolve on the
    workspace's OWN host (remote namespaced -> that host; otherwise the
    legacy active host / local machine) — the same resolution execute_tool
    uses, so the schemas and the prompt's env line can never describe two
    different hosts."""
    # #1369: the run's scheduled posture drops TodoWrite's `objective`
    # from the advertised schema (the schema-side braces of #1369's
    # guard); a delegated fire must never see it either.
    schemas = get_schemas(workspace=workspace, scheduled=scheduled)
    allowed: dict[str, dict] = {}
    for s in schemas:
        n = s["function"]["name"]
        if n in _ALWAYS_EXCLUDED:
            continue
        allowed[n] = s
    if defn.tools is not None:
        allowed = {n: s for n, s in allowed.items() if n in set(defn.tools)}
    for n in defn.disallowed_tools:
        allowed.pop(n, None)
    return list(allowed.values())


def _sub_agent_system_prompt(
    defn: AgentDef,
    workspace: str,
    workspace_notes: str = "",
    memory_workspace: str | None = None,
    shelf_selection: list | None = None,
) -> str:
    """System prompt for a sub-agent run: its definition body plus the
    same environment grounding the parent gets (env line, workspace
    notes, skills index) so commands and paths are valid for the host.
    memory_workspace (#346): the parent turn's canonical memory key —
    the pre-rebind workspace root — so the injected index reads the
    same store the sub's memory tool calls resolve to. None falls back
    to `workspace` (direct renders, tests).
    shelf_selection (#1383): the parent conversation's cached shelf
    selection — a sub-agent INHERITS the parent's shelf, not the store.
    None (default) renders the full index, today's behavior."""
    from backend.agent import remote as remote_mod
    from backend.agent.loop import (
        _agents_notes,
        _local_env_line,
    )

    # #188: ONE host resolution for the whole prompt — the env line, the
    # prose tool list, and (via run_sub_agent) the schemas all derive from
    # the workspace's owning host, never from the legacy active host or
    # the client's os.name.
    host = remote_mod.remote_for_workspace(workspace)
    if host is None and remote_mod.parse_ns(workspace) is None:
        # Local workspace: keep the legacy fallback to the active host
        # (its tools execute there when connected).
        host = remote_mod.get_remote()
    if host is not None:
        # Tools forward to the host, so the sub-agent needs the HOST's
        # environment grounding (OS/shell/workspace), not this machine's.
        env = host.env_line(workspace)
    else:
        env = _local_env_line(workspace)
    # #181: derive the prose from the SAME computation as _resolve_tools,
    # so the prompt can never name (or omit) a tool the schemas disagree
    # with. The only prose-only names are the shell line's annotations.
    from backend.agent.tools import tool_prose_list

    resolved = _resolve_tools(defn, workspace=workspace)
    tools_ann = {"bash": "shell commands"}
    if host is not None and host.windows:
        tools_ann["powershell"] = "Windows PowerShell"
    elif host is None and os.name == "nt":
        tools_ann["powershell"] = "Windows PowerShell"
    tools_line = tool_prose_list(resolved, tools_ann)
    prompt = (
        f"You are a sub-agent (agent_type: {defn.name}) spawned by a "
        f"parent agent. {defn.body}\n\n"
        f"{env}\n\n"
        f"{tools_line}\n\n"
        "Guidelines:\n"
        "- You cannot ask the user questions: decide for yourself, act on "
        "the most reasonable interpretation, and report the assumption in "
        "your final message.\n"
        "- You cannot spawn sub-agents of your own.\n"
        "- Your final message is the only thing the parent receives. Make "
        "it self-contained: what you did, what you changed (paths), what "
        "you verified, and any assumptions or follow-ups.\n"
        "- The user sees your streamed text live in the parent's transcript. "
        "Lead with a one-line summary of what you're doing, then work.\n"
        "- Paths are relative to the workspace root.\n"
    )
    if defn.read_only:
        # Write-flavored git advice must not reach a read-only agent:
        # explore holds the shell for inspection commands only.
        prompt += (
            "- Use the shell only for read-only commands (inspection and "
            "status checks); never write files or change git state.\n"
        )
    else:
        prompt += (
            "- Git work goes through the bash tool (git is on PATH); "
            "never open git's interactive editor - pass -m to commit.\n"
        )
    # #334: the notes arrive from the parent (which fetched them already —
    # remotely through the channel); the sync fallback covers direct calls.
    notes = workspace_notes if workspace_notes else _agents_notes(workspace)
    if notes:
        prompt += f"\n\n---\n\n{notes}"
    skill_index = skill_registry.index_for_prompt()
    if skill_index:
        prompt += f"\n\n---\n\n{skill_index}"
    # #182: sub-agents resolving the memory tools get the same
    # persistent-memory block the parent gets, so the tool description's
    # claim ("the index of saved memories is in your system prompt every
    # turn") is true in every context where the tool is offered. The
    # index is project-keyed to the workspace the sub-agent is spawned
    # into and empty for a fresh project (matching the parent).
    from backend.agent import memory as memory_mod

    resolved_names = {s["function"]["name"] for s in resolved}
    if set(MEMORY_TOOLS) & resolved_names:
        try:
            # #346: key the index to the canonical root the parent
            # resolved (pre-rebind), matching what the sub's memory
            # tool calls resolve to through the funnel injection.
            memory_block = memory_mod.index_for_prompt(
                memory_workspace or workspace
            )
            # #1383: inherit the parent's shelf when the parent handed
            # one down. The selection is matched against the CURRENT
            # index lines (a slug deleted since the cache renders
            # skipped silently); any failure falls back to the full
            # index — the sub's block never fails to build.
            if memory_block and shelf_selection:
                from backend.agent import memory_shelf

                lines = memory_shelf.parse_index_lines(memory_block)
                # Review round: the tier-2 remainder needs the store's real
                # trimmed count (the hardcoded 0 hid entries the index cap
                # trimmed - the sub reported an incomplete remainder and
                # dropped the trimmed annotation the parent's render carries).
                try:
                    _trimmed = memory_shelf.trimmed_count(
                        memory_workspace or workspace
                    )
                except Exception:  # noqa: BLE001
                    _trimmed = 0
                memory_block = memory_shelf.render_shelf(
                    memory_block, lines, shelf_selection, _trimmed
                )
        except Exception:  # noqa: BLE001 — optional context never breaks a turn
            memory_block = ""
        if memory_block:
            prompt += f"\n\n---\n\n{memory_block}"
    return prompt


def _resolve_subagent_model(chat_scope: str | None = None) -> tuple[str, str]:
    """Resolve the model scope a sub-agent's model calls run on (#383).

    Precedence: the spawning chat's pin (``chat_scope``, complete
    "provider::model" — the per-chat sub-agent dropdown) > the global
    ``subagent_provider`` setting > the parent's model ("" = inherit,
    the original behavior). The value is passed straight through as
    model_client.chat's per-call ``model`` override — a bare provider
    name routes at that provider's configured model, "provider::model"
    also pins the model (same syntax the parent loop uses; unknown
    providers raise ModelError inside chat, but we pre-validate here so
    a misconfigured scope fails the spawn with a structured error
    instead of mid-stream). Returns (model, error): error "" means go,
    non-empty means the spawn should fail with it.
    """
    raw = (chat_scope or "").strip()
    if not raw:
        raw = (load_config().get("subagent_provider") or "").strip()
    if not raw:
        return "", ""
    provider_name = raw.partition("::")[0]
    if provider_name not in (load_config().get("providers") or {}):
        return "", (
            f"Unknown provider '{provider_name}' in subagent routing "
            f"'{raw}'. Check Settings → Providers."
        )
    # Normalize: a bare provider name must carry its model — chat's bare-id
    # branch would keep the AMBIENT (parent's) provider, silently defeating
    # the routing. Qualify it so base+key+model all swap.
    if "::" not in raw:
        model = (load_config()["providers"][provider_name].get("model") or "")
        raw = f"{provider_name}::{model}" if model else raw
    return raw, ""


async def _run_sub_agent_turn(
    messages: list[dict],
    tools: list[dict],
    sub_model: str,
    cancel_ev: asyncio.Event,
    on_event,
    conversation_id: int | None,
) -> tuple[str, dict, list[str], float | None]:
    """Run one sub-agent model call and return (outcome, state, acc, cost).


    The call is raced against parent cancellation and a first-byte
    watchdog. `state`/`acc` are this turn's (returned so the caller can
    read the streamed content and tool calls):

    - "completed": the stream finished on its own. A ModelError propagates
      out of the call. The watchdog never truncates a stream that keeps
      producing -- it only fires on total silence past the window -- so a
      multi-chunk stream is consumed in full.
    - "cancelled": a parent Stop interrupted the in-flight stream.
    - "hung": no first byte arrived within
      SUB_AGENT_NO_FIRST_BYTE_TIMEOUT; the stream was cancelled.

    The same helper is used for the grace turn, so the final call gets the
    same hang protection as every other. `cost` is this turn's billed spend,
    returned so the caller can sum it into the sub-agent's total (the DB
    write happens here, per #1245).
    """
    state: dict = {"content": "", "tool_calls": None, "finish": None}
    acc: list[str] = []
    # Per-turn billed spend, accumulated here and returned to the caller.
    turn_cost: float | None = None

    async def _consume_stream(stream) -> None:
        # Consume one model stream into state/acc.
        nonlocal turn_cost
        async for ev in stream:
            if cancel_ev.is_set():
                return
            if ev["type"] in {"content", "thinking", "tool_calls"}:
                # First real response byte: arm the watchdog's early exit so
                # a slow-but-live provider is never misclassified as hung.
                first_byte_event.set()
            if ev["type"] == "content":
                acc.append(ev["text"])
                if on_event:
                    on_event({"type": "text", "text": ev["text"]})
            elif ev["type"] == "thinking":
                # UI-only telemetry; never record reasoning in the transcript.
                if on_event:
                    on_event({"type": "thinking", "text": ev.get("text", "")})
            elif ev["type"] == "tool_calls":
                state["tool_calls"] = ev["tool_calls"]
            elif ev["type"] == "finish":
                state["finish"] = ev.get("reason")
            elif ev["type"] == "usage":
                # #1245: persist the sub's billed spend at the POINT OF
                # BILLING, exactly as the parent loop does. A sub-agent's
                # calls are billed too, and a cancelled or errored sub
                # keeps the spend of the calls it already made.
                # add_conversation_cost is an atomic increment, so the
                # per-call writes sum correctly alongside the parent's.
                # #1342: the shared token counter takes the same call's
                # prompt+completion tokens - a child's spend is visible
                # on the dial's meter like any billed call.
                if conversation_id is not None:
                    _u1342 = ev.get("usage") or {}
                    _pt = _u1342.get("prompt_tokens")
                    _ct = _u1342.get("completion_tokens")
                    if _pt is not None and _ct is not None:
                        try:
                            from backend.db.database import (
                                add_conversation_tokens as _add_tok,
                            )
                            await _add_tok(
                                conversation_id, int(_pt) + int(_ct)
                            )
                        except Exception:  # noqa: BLE001 - best-effort
                            pass
                _u = ev.get("usage") or {}
                call_cost = _u.get("cost")
                if call_cost is not None:
                    try:
                        call_cost = float(call_cost)
                    except (TypeError, ValueError):
                        call_cost = None
                if call_cost is not None:
                    turn_cost = (turn_cost or 0.0) + call_cost
                if conversation_id is not None and (
                    call_cost is not None
                    or (_u.get("completion_tokens", 0) or 0)
                ):
                    # Cancellation-safe (#1245): this consumer runs as a
                    # task the parent Stop cancels (see the consume/cancel
                    # race below), and CancelledError is a BaseException --
                    # so a cancel landing inside the write would skip
                    # commit() and silently DISCARD the increment while the
                    # provider had already billed the call. Shield the
                    # write, then drain it before re-raising, so the spend
                    # of a cancelled sub-agent turn is durably recorded.
                    _cost_task = asyncio.ensure_future(
                        add_conversation_cost(
                            conversation_id,
                            call_cost,
                            int(_u.get("completion_tokens", 0) or 0),
                        )
                    )
                    try:
                        await asyncio.shield(_cost_task)
                    except asyncio.CancelledError:
                        # Let the shielded write finish, then propagate.
                        try:
                            await _cost_task
                        except Exception:  # noqa: BLE001
                            pass
                        raise
                    except Exception:  # noqa: BLE001
                        # Best-effort: cost tracking must not fail the sub.
                        pass

    async def _consume() -> None:
        # Image parts in tool results need a vision-capable model: when
        # the provider is DEFINITIVELY non-vision (the #430 probe), strip
        # the pixels before the first call. When the probe cannot decide
        # (None), #430's contract says send the pixels and rely on the
        # reactive #428 retry as the backstop -- so that backstop must
        # exist here too (issue #974: it was parent-loop-only, and an
        # unknown probe plus a rejecting provider killed the whole run).
        # Rebinding (not just mutating) `messages` needs nonlocal so the
        # strip also covers the grace turn's follow-up call.
        nonlocal messages
        _vcfg = None
        if model_client.has_image_parts(messages):
            from backend.agent import vision as vision_mod

            _vcfg = model_client._resolve_call_cfg(
                dict(load_config()), sub_model or "", None
            )
            _verdict = await vision_mod.capability_capped(
                _vcfg["api_base"], _vcfg["model"]
            )
            if _verdict is False:
                messages, _n_stripped = model_client.strip_image_parts(messages)
                model_client.merge_note_into_first_system(
                    messages, model_client.IMAGE_NOVISION_NOTE
                )
        # One text-only retry after a provider image-input rejection
        # (#428, mirrored from the parent loop for #974). The rejection
        # is raised at header time -- before any stream byte flows -- so
        # the retry starts with a clean accumulator. One shot: if the
        # text-only context still fails, it is a real provider problem
        # and the caller's ModelError path surfaces it.
        _image_retry_spent = False
        while True:
            try:
                stream = await model_client.chat(
                    messages, tools=tools, stream=True,
                    **({"model": sub_model} if sub_model else {}),
                )
                await _consume_stream(stream)
                break
            except model_client.ModelImageRejected as e:
                if _image_retry_spent or cancel_ev.is_set():
                    raise
                _image_retry_spent = True
                state["_image_retry"] = True
                messages, n_stripped = model_client.strip_image_parts(messages)
                model_client.merge_note_into_first_system(
                    messages, model_client.IMAGE_REJECTION_NOTE
                )
                log.info(
                    "sub-agent image rejection retry: stripped %d image "
                    "part(s), retrying text-only (%s)", n_stripped, e,
                )
                # The rejection is ground truth: cache it so later turns
                # on this provider pre-strip without a failed request
                # (#430), exactly as the parent loop does. Best-effort.
                try:
                    if _vcfg is not None:
                        from backend.agent import vision as vision_mod

                        vision_mod.record_rejection(
                            _vcfg["api_base"], _vcfg["model"]
                        )
                except Exception:  # noqa: BLE001
                    pass

    # Race the model call against cancellation only. A parent Stop must
    # interrupt an in-flight sub-agent model call promptly, not wait for the
    # stream to end on its own.
    consume_task = asyncio.create_task(_consume())
    cancel_task = asyncio.create_task(cancel_ev.wait())

    # A separate watchdog: if the model call sends no first response byte
    # within the window (dead single slot, issue #550) it cancels the
    # consume task and flags the turn hung -- a hang that would otherwise
    # keep the sub silent for up to CHAT_READ_TIMEOUT with the parent
    # blocking on the batch and no stage visibility. It is deliberately NOT
    # in the asyncio.wait race: completing it when the first byte arrives
    # must not itself end the turn, only total silence past the window does.
    # `watchdog_fired` is the single source of truth for whether the watchdog
    # cancelled the stream -- checking consume_task.done() is not enough,
    # because a watchdog cancel also makes consume_task done.
    first_byte_event = asyncio.Event()
    watchdog_fired = False

    async def _watchdog() -> None:
        nonlocal watchdog_fired
        try:
            await asyncio.wait_for(
                first_byte_event.wait(), timeout=SUB_AGENT_NO_FIRST_BYTE_TIMEOUT
            )
        except asyncio.TimeoutError:
            watchdog_fired = True
            consume_task.cancel()

    watch_task = asyncio.create_task(_watchdog())
    try:
        done, _ = await asyncio.wait(
            {consume_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if consume_task in done and not watchdog_fired:
            # The stream finished on its own. Propagate a ModelError; this
            # wins over a late watchdog or cancel.
            consume_task.result()
        elif cancel_task in done:
            # A parent Stop interrupts the in-flight stream promptly.
            consume_task.cancel()
            try:
                await consume_task
            except (asyncio.CancelledError, model_client.ModelError):
                pass
        # else: the watchdog fired -- consume_task was cancelled by it, and
        # is drained in the finally below.
    finally:
        cancel_task.cancel()
        watch_task.cancel()
        if not consume_task.done():
            consume_task.cancel()
            try:
                await consume_task
            except (asyncio.CancelledError, model_client.ModelError):
                pass

    if watchdog_fired and not cancel_ev.is_set():
        return ("hung", state, acc, turn_cost)
    if cancel_ev.is_set():
        return ("cancelled", state, acc, turn_cost)
    return ("completed", state, acc, turn_cost)


async def run_sub_agent(
    defn: AgentDef,
    prompt: str,
    workspace: str,
    cancel_ev: asyncio.Event | None = None,
    on_event=None,
    gate=None,
    run_label: str = "",
    conversation_id: int | None = None,
    workspace_notes: str = "",
    memory_workspace: str | None = None,
    # #383: the spawning chat's pinned sub-agent scope (complete
    # "provider::model" or "" = no pin). Empty falls through to the global
    # subagent_provider setting, then the parent's model.
    chat_scope: str = "",
    # #1369: the parent run's scheduled posture. An unattended fire
    # delegates unattended: the child must never see or write the
    # fire-prompt blob as session_goal (schema side: _resolve_tools;
    # executor side: the dispatch funnel below).
    scheduled: bool = False,
    # #1342: v1 - children get their own dials (unset unless the
    # dispatcher sets them); the parent's ceiling does NOT silently
    # include children. The child's spend still counts into the shared
    # per-conversation token counter (the dial's meter), so a child's
    # calls are visible on the spent line like any billed call.
    token_ceiling: int | None = None,
    # #1383: the parent conversation's cached shelf selection, handed
    # down by spawn_batch. A sub-agent inherits the parent's shelf;
    # None (default) renders the full index.
    shelf_selection: list | None = None,
    # #1383: the parent run's task text (the conversation's opening
    # user message / the fire prompt). A spawn whose prompt differs from
    # it gets one selector call of its own; None disables the own-task
    # check (inherit-only, today's direct-call behavior).
    parent_task_text: str = "",
) -> dict:
    """Run one sub-agent to completion. Returns the tool-result dict for
    the parent: final message, status, and a transcript snapshot.

    Never raises. A model error becomes status='error' with the message;
    cancellation becomes status='cancelled' with whatever was produced.
    `gate` is the parent loop's access-mode coroutine factory
    (loop.make_gate): the sub-agent's tool calls pass through the same
    approval gate as the parent's, so delegation cannot launder
    permissions.
    """
    cancel_ev = cancel_ev or asyncio.Event()
    # The sub-agent starts on the workspace it was handed.
    run_workspace = str(workspace)

    # Routing: resolve the model scope once per spawn (#383: the chat's
    # pin > global subagent_provider > inherit the parent's model). A bad
    # provider name errors the spawn with a structured result — the
    # parent's turn survives (spawn_batch isolates per call) — and no
    # model call is ever made.
    sub_model, routing_error = _resolve_subagent_model(chat_scope)
    if routing_error:
        return {
            "agent_type": defn.name,
            "status": "error",
            "turns": 0,
            "output": f"error: {routing_error}",
            "error": routing_error,
            "transcript": [],
        }

    # #346: the sub's memory calls resolve to the parent's canonical
    # root (handed down pre-rebind) when present; funnel injection from
    # the run workspace covers every other shape.
    sub_memory_workspace = memory_workspace or memory_workspace_for(run_workspace)

    async def _exec(name: str, args: dict, tool_call_id: str = "") -> dict:
        def on_chunk(chunk: str) -> None:
            if on_event and chunk:
                on_event({"type": "tool_progress", "tool_call_id": tool_call_id, "chunk": chunk})

        async def execute(name: str, args: dict, path: str) -> dict:
            return await execute_tool(
                name, args, path,
                on_chunk=on_chunk if on_event else None,
                # #303: chat-scoped tools (search_conversation_history)
                # need the calling chat's id. branch_select left the
                # chat-scoped set with the direct world (#361).
                conversation_id=conversation_id,
                # #346: memory calls resolve to the parent turn's
                # canonical root (handed down pre-rebind); the funnel
                # ignores the kwarg for every other tool.
                memory_workspace=sub_memory_workspace,
                # #1369: the parent's scheduled posture reaches the
                # funnel, so a delegated TodoWrite on a fire still has
                # its echoed objective dropped (the executor guard).
                scheduled=scheduled,
            )
        result = await execute(name, args, run_workspace)
        return result

    # #1383: the sub's own-task selector input. The inherited selection
    # is the default shelf; a spawn whose prompt differs from the parent's
    # task (the parent hands its opening text down for comparison) gets
    # one selector call of its own, capped the same way. Any failure
    # falls back to the inherited selection, then the full index.
    _shelf_sel = shelf_selection
    if parent_task_text and prompt != parent_task_text:
        try:
            from backend.agent import memory_shelf

            _key = (sub_memory_workspace or run_workspace, prompt)
            _own = _SUB_SHELF_CACHE.get(_key)
            if _own is None:
                # The sub's conversation_id is the PARENT's chat (#303):
                # writing the sub's own-task selection there would clobber
                # the parent's cache. One selector call per (workspace,
                # task), memoised for the process; failure falls back to
                # the inherited selection.
                # Review round: the own-task selector runs on the sub's
                # resolved model scope (#1383 spec: the selector is the
                # run's own configured model); its usage bills to the
                # parent conversation like any sub spend (#303/#1245).
                _own_state = await memory_shelf.select_for(
                    sub_memory_workspace or run_workspace, prompt,
                    model=sub_model,
                    conversation_id=conversation_id,
                )
                _own = (_own_state or {}).get("selections") or None
                _SUB_SHELF_CACHE[_key] = _own
            if _own:
                _shelf_sel = _own
        except Exception:  # noqa: BLE001 — a failed own-task call never breaks a spawn
            pass

    messages = [
        {
            "role": "system",
            "content": _sub_agent_system_prompt(
                defn, workspace,
                workspace_notes=workspace_notes,
                memory_workspace=memory_workspace,
                shelf_selection=_shelf_sel,
            ),
        },
        {"role": "user", "content": prompt},
    ]
    tools = _resolve_tools(defn, workspace=run_workspace, scheduled=scheduled)
    loaded_skills: list[str] = []
    transcript: list[dict] = []
    # #1245: the sub's own billed spend — OpenRouter reports per-call
    # usage.cost; other providers leave it None (stays None throughout).
    sub_cost: float | None = None

    def _record(role: str, content, **extra):
        entry = {"role": role, "content": content, **extra}
        transcript.append(entry)
        return entry

    _record("user", prompt)

    async def _exec_tool_calls(tool_calls, *, interruptible: bool) -> bool:
        """Execute a turn's tool calls, appending tool results to messages.

        Returns True when cancellation interrupted the batch (the pending
        call is recorded as intent, not result) — only possible when
        `interruptible`; the grace turn runs its calls to completion.
        """
        nonlocal status, final_text
        for tc in tool_calls:
            if interruptible and cancel_ev.is_set():
                status = "cancelled"
                # The model streamed this call but the parent stopped
                # before it executed: record the intent, not a result.
                _record(
                    "assistant",
                    "".join(acc),
                    tool_calls=[tc],
                    note="tool call interrupted before execution",
                )
                final_text = "".join(acc)
                return True
            name = tc["function"]["name"]
            args = {}
            # #445: per-call duration; None unless the call executed,
            # so a malformed-args call records no timing (and never a
            # stale one from the previous call).
            duration_ms = None
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError as e:
                result = {"error": f"Invalid JSON arguments: {e}"}
            else:
                if on_event:
                    on_event(
                        {
                            "type": "tool_start",
                            "tool_call_id": tc.get("id", ""),
                            "name": name,
                            "args": args,
                        }
                    )
                # #445: server-side wall clock for this call (gate wait
                # included) - the transcript entry carries it so a
                # reloaded sub-agent trace shows real durations.
                _t0 = time.monotonic()
                if name == "load_skill":
                    result = skill_registry.load_skill_into_messages(
                        args, loaded_skills, messages
                    )
                else:
                    # #188 belt-and-braces: the allowlist is enforced at
                    # execution time too, not only when the schemas were
                    # listed — normal and grace turns alike get no wider
                    # tool access than the agent's tool set.
                    allowed_names = {
                        s["function"]["name"] for s in tools
                    }
                    if name not in allowed_names:
                        result = {
                            "error": (
                                f"Tool '{name}' is not in agent "
                                f"'{defn.name}'s allowed tool set."
                            )
                        }
                    elif gate is not None:
                        # Access mode applies to sub-agents too: the
                        # parent's gate decides before anything runs.
                        # None = approved (execute below); a dict is the
                        # denial/plan-block error result.
                        result = await gate(name, args, tc.get("id", ""))
                    else:
                        result = None
                    if result is None:
                        result = await _exec(name, args, tc.get("id", ""))
                duration_ms = int((time.monotonic() - _t0) * 1000)
                if on_event:
                    on_event(
                        {
                            "type": "tool_result",
                            "tool_call_id": tc.get("id", ""),
                            "name": name,
                            "result": result,
                            "duration_ms": duration_ms,
                        }
                    )

            result_str = json.dumps(result)
            if len(result_str) > MAX_RESULT_CHARS:
                result_str = result_str[:MAX_RESULT_CHARS] + "…[truncated]"
            # A tool result that attached an image (view_image) becomes a
            # multimodal parts list for the sub's LLM call — the same
            # live-call shape the parent loop builds (loop.py). Text-only
            # tool messages made every sub-agent blind to images, which
            # silenced image-reviewing skill agents (impeccable's motion
            # reviewer reads PNG filmstrip evidence; CodeRabbit on #969).
            image_rel = result.get("image") if isinstance(result, dict) else None
            data_url = load_data_url(image_rel) if image_rel else None
            tool_content: str | list = result_str
            if data_url:
                tool_content = [
                    {"type": "text", "text": result_str},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ]
            _record(
                "tool",
                result_str,
                tool_call_id=tc.get("id", ""),
                name=name,
                args=args,
                # #445: server-measured duration rides the snapshot.
                duration_ms=duration_ms,
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": tool_content,
                }
            )
        return False

    final_text = ""
    status = "completed"
    error: str | None = None
    turns = 0
    grace_note: str | None = None
    image_retry_note: str | None = None

    try:
        # One grace turn past the budget: when the loop exhausts max_turns
        # without a final answer, the model gets exactly one more call with
        # tools still available, told to converge NOW — so an explore-heavy
        # run can still write its deliverable instead of dying on tool calls.
        grace = False
        # #190: closing turns carry at most one convergence nudge — a new
        # nudge replaces the previous one in place instead of accumulating.
        nudge_idx: int | None = None
        for turn in range(max(defn.max_turns, 1)):
            turns = turn + 1
            if cancel_ev.is_set():
                status = "cancelled"
                break

            # Budget awareness: near the end of the budget, tell the model
            # to start converging (it cannot course-correct on a budget it
            # does not know exists).
            remaining = defn.max_turns - turns
            if (
                not grace
                and remaining >= 0
                and remaining < max(3, defn.max_turns // 5)
            ):
                if remaining == 0:
                    # #190: this turn is NOT final — the for-else below
                    # grants one grace wrap-up turn when it ends on tool
                    # calls, so the text must not claim otherwise.
                    note = (
                        "The turn budget ends after this turn; one wrap-up "
                        "turn may follow. Produce your final answer now."
                    )
                else:
                    note = (
                        f"{remaining} turn{'s' if remaining != 1 else ''} "
                        "remain. Start converging now: complete the "
                        "deliverable and produce your final answer."
                    )
                if nudge_idx is not None:
                    # #190: replace, don't accumulate.
                    messages[nudge_idx] = {"role": "user", "content": note}
                else:
                    messages.append({"role": "user", "content": note})
                    nudge_idx = len(messages) - 1

            # One model call for this turn, raced against parent cancellation
            # and a first-byte watchdog. A sub that sends no first response
            # byte within the window (dead single slot, issue #550) is
            # surfaced as hung instead of pulsing "running" for up to
            # CHAT_READ_TIMEOUT; a stream that keeps producing is consumed in
            # full (the watchdog never truncates it).
            outcome, state, acc, turn_cost = await _run_sub_agent_turn(
                messages, tools, sub_model, cancel_ev, on_event, conversation_id,
            )
            # #1245: fold this turn's billed spend into the sub-agent total.
            # A None turn_cost means the provider did not report usage.cost --
            # genuinely unknown, kept distinguishable from a known zero -- so
            # only sum it in when it was actually reported.
            if turn_cost is not None:
                sub_cost = (sub_cost or 0.0) + turn_cost
            if state.get("_image_retry"):
                image_retry_note = IMAGE_RETRY_RESULT_NOTE
            if outcome == "hung" and not cancel_ev.is_set():
                status = "hung"
                final_text = (
                    f"[sub-agent: no response from {sub_model or 'provider'} "
                    f"after {int(SUB_AGENT_NO_FIRST_BYTE_TIMEOUT)}s]"
                )
                break
            if cancel_ev.is_set():
                status = "cancelled"
                # Cancellation mid-stream: keep whatever the model said
                # before the interrupt — the partial turn is the record of
                # what the sub-agent was doing when it was stopped.
                partial = "".join(acc)
                if partial:
                    _record("assistant", partial, tool_calls=None,
                            note="interrupted mid-turn")
                    final_text = partial
                break

            content = "".join(acc)
            tool_calls = state["tool_calls"]
            _record("assistant", content, tool_calls=tool_calls)

            if not tool_calls:
                final_text = content
                break

            # Empty assistant text + tool_calls: some strict templates
            # reject the following user/tool message unless an assistant
            # message precedes it — emit "" explicitly rather than None.
            messages.append(
                {
                    "role": "assistant",
                    "content": content or "",
                    "tool_calls": tool_calls,
                }
            )

            if await _exec_tool_calls(tool_calls, interruptible=True):
                break
        else:
            # for-else: loop exhausted the turn budget without a final answer.
            # One grace turn: force convergence with tools still available so
            # the deliverable (e.g. the file) actually gets written. Hard
            # bound: exactly one extra model call.
            if status == "completed":
                status = "max_turns"
                grace = True
                turns += 1
                # User role: strict templates reject a system message after
                # the first ("System message must be at the beginning").
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Turn budget exhausted. Produce your final answer "
                            "NOW — finish/complete any pending deliverable "
                            "(e.g. write the file) with what you have. No "
                            "further exploration."
                        ),
                    }
                )
                # Same race as every turn: the grace call gets the same
                # first-byte watchdog protection, so a hang in the final call
                # is surfaced too (issue #550), not left blocking for up to
                # CHAT_READ_TIMEOUT.
                # Resolved as a plain if/elif chain (a `break` is not valid in
                # a for-else else-clause).
                g_outcome: str = "completed"
                g_turn_cost: float | None = None
                # Bound even when the call raises ModelError (the
                # except below leaves it unassigned): the retry-note
                # fold below must not NameError on an errored grace
                # call.
                g_state: dict = {}
                try:
                    g_outcome, g_state, g_acc, g_turn_cost = (
                        await _run_sub_agent_turn(
                            messages, tools, sub_model, cancel_ev, on_event,
                            conversation_id,
                        )
                    )
                except model_client.ModelError as e:
                    status = "error"
                    error = f"{type(e).__name__}: {e}"
                    g_outcome = "error"
                # #1245: fold the grace turn's billed spend into the total.
                # Same None rule as the regular turn: an unreported cost stays
                # unknown, a reported (even explicitly zero) cost is summed.
                if g_turn_cost is not None:
                    sub_cost = (sub_cost or 0.0) + g_turn_cost
                if g_state.get("_image_retry"):
                    image_retry_note = IMAGE_RETRY_RESULT_NOTE
                if g_outcome == "error":
                    pass
                elif g_outcome == "hung" and not cancel_ev.is_set():
                    status = "hung"
                    final_text = (
                        f"[sub-agent: no response from {sub_model or 'provider'} "
                        f"after {int(SUB_AGENT_NO_FIRST_BYTE_TIMEOUT)}s] "
                        "(grace turn)"
                    )
                    grace_note = (
                        "hung on the grace turn: no response from the provider"
                    )
                elif g_outcome == "cancelled":
                    status = "cancelled"
                    partial = "".join(g_acc)
                    if partial:
                        _record(
                            "assistant", partial, tool_calls=g_state["tool_calls"],
                            note="grace turn interrupted mid-stream",
                        )
                        final_text = partial
                else:
                    content = "".join(g_acc)
                    tool_calls = g_state["tool_calls"]
                    _record("assistant", content, tool_calls=tool_calls,
                            note="grace turn (budget exhausted)")
                    if tool_calls:
                        # Execute the grace turn's tool calls, then stop
                        # regardless — the grace turn is the last one.
                        messages.append(
                            {
                                "role": "assistant",
                                "content": content,
                                "tool_calls": tool_calls,
                            }
                        )
                        # Not interruptible: the grace turn is the final call,
                        # its tool calls run to completion.
                        await _exec_tool_calls(tool_calls, interruptible=False)
                        status = "max_turns"
                        final_text = content or (
                            "[sub-agent hit its turn budget; grace turn ended on "
                            "tool calls without a final answer]"
                        )
                        grace_note = (
                            "hit turn budget; grace turn ended on tool calls "
                            "without a final answer"
                        )
                    else:
                        if content:
                            grace_note = (
                                "hit turn budget; produced output in a final "
                                "wrap-up turn"
                            )
                        else:
                            grace_note = "hit turn budget without a final answer"
                        final_text = content or (
                            "[sub-agent hit its turn budget without a final answer]"
                        )
    except Exception as e:  # noqa: BLE001 — a sub-agent must never kill the parent
        status = "error"
        error = f"{type(e).__name__}: {e}"

    # Clip the transcript snapshot so one runaway run cannot bloat the DB.
    snap = json.dumps(transcript)
    if len(snap) > MAX_TRANSCRIPT_CHARS:
        snap = json.dumps(
            {
                "note": "transcript too large to store",
                "head": snap[:MAX_TRANSCRIPT_CHARS],
            }
        )
        transcript = [{"note": "transcript too large to store"}]

    result: dict = {
        "agent_type": defn.name,
        "status": status,
        "turns": turns,
        "output": final_text or (f"error: {error}" if error else ""),
        **({"error": error} if error else {}),
        **(
            {"note": _result_note}
            if (_result_note := grace_note or image_retry_note)
            else {}
        ),
        # #1245: the sub's own billed spend (OpenRouter per-call usage.cost
        # summed over the sub's model calls; None = provider without cost
        # reporting). The sub's calls never pass the parent loop's persist.
        **({"cost_spent": sub_cost} if sub_cost is not None else {}),
        "transcript": transcript,
    }
    return result


# ------------------------------------------------------------------ batch


async def spawn_batch(
    calls: list[dict],
    workspace: str,
    cancel_ev: asyncio.Event,
    on_event=None,
    gate=None,
    conversation_id: int | None = None,
    workspace_notes: str = "",
    memory_workspace: str | None = None,
    # #383: the spawning chat's pinned sub-agent scope, resolved once per
    # parent turn; handed to every sub-agent of the batch. Empty = no pin
    # (the sub resolves global > inherit).
    chat_scope: str = "",
    # #1369: the parent run's scheduled posture, handed to every sub-agent
    # of the batch (an unattended fire delegates unattended).
    scheduled: bool = False,
    # #1342: v1 - children get their own dials, unset unless the
    # dispatcher sets them per spawn; the parent's ceiling does not
    # silently include children. Threaded to every sub of the batch.
    token_ceiling: int | None = None,
    # #1383: the parent conversation's cached shelf selection and the
    # parent's task text, threaded to every sub of the batch (inherit
    # the parent's shelf; own-task spawns get one selector call each).
    shelf_selection: list | None = None,
    parent_task_text: str = "",
) -> dict[str, dict]:
    """Run every spawn_agent call in one parent turn in parallel (capped
    by MAX_CONCURRENT via a semaphore). Returns {call_id: result}.

    Each call: {call_id, agent_type, prompt}. Never raises per call — a
    bad agent_type or prompt returns a structured error result so the
    parent's turn survives. `gate` threads the access-mode gate (see
    run_sub_agent) into every sub-agent of the batch.
    `memory_workspace` (#346) threads the parent turn's canonical memory
    key (its pre-rebind workspace root) into every sub-agent, so a
    sub's save/read resolves the same store the parent's prompt block
    injected.
    """
    sem = asyncio.Semaphore(MAX_CONCURRENT)

    async def _one(call: dict) -> tuple[str, dict]:
        call_id = call["call_id"]
        async with sem:
            defn = get_agent_def(call.get("agent_type") or "")
            if defn is None:
                available = ", ".join(d["name"] for d in list_agents())
                return call_id, {
                    "error": f"Unknown agent_type: {call.get('agent_type')}",
                    "available": available,
                }
            prompt = str(call.get("prompt") or "").strip()
            if not prompt:
                return call_id, {"error": "spawn_agent requires a prompt"}

            # Namespace this agent's gate keys by the spawn call id: two
            # parallel sub-agents (or the parent) can emit the same tool
            # call id, and the pending-answer map would collide.
            agent_gate = (
                (lambda n, a, cid: gate(n, a, f"{call_id}:{cid}")) if gate else None
            )

            agent_id = call.get("agent_id")
            if on_event:
                on_event(
                    {
                        "type": "sub_agent_spawned",
                        "agent_id": agent_id,
                        "call_id": call_id,
                        "agent_type": defn.name,
                        "prompt": prompt,
                    }
                )

            def _forward(ev: dict):
                # Wrap inner events as sub_agent_progress. call_id always
                # identifies the parent spawn; tool_call_id stays distinct so
                # nested output and results route within this run.
                inner = dict(ev)
                kind = inner.pop("type", None)
                inner_call_id = inner.pop("call_id", None)
                tool_call_id = inner.pop("tool_call_id", None)
                if kind in {"tool_start", "tool_progress", "tool_result"}:
                    tool_call_id = tool_call_id or inner_call_id
                on_event(
                    {
                        "agent_id": agent_id,
                        **inner,
                        "call_id": call_id,
                        **({"tool_call_id": tool_call_id} if tool_call_id else {}),
                        **(
                            {"approval_call_id": inner_call_id}
                            if kind in {"approval_request", "approval_decision"} and inner_call_id
                            else {}
                        ),
                        "kind": kind,
                        "type": "sub_agent_progress",
                    }
                )

            # #445: the sub-run's own wall time (queue wait before the
            # semaphore released is NOT included - the parent's spawn
            # tool row carries that). Rides sub_agent_done only.
            _sub_t0 = time.monotonic()
            result = await run_sub_agent(
                defn,
                prompt,
                workspace,
                cancel_ev=cancel_ev,
                on_event=_forward if on_event else None,
                gate=agent_gate,
                run_label=call_id,
                # #303: chat-scoped tools resolve to the PARENT chat.
                conversation_id=conversation_id,
                workspace_notes=workspace_notes,
                # #346: memory resolves to the parent's canonical root.
                memory_workspace=memory_workspace,
                # #383: the spawning chat's sub-agent model pin.
                chat_scope=chat_scope,
                # #1369: unattended-fire posture reaches the sub-agent.
                scheduled=scheduled,
                # #1342: the child's own dial (unset unless the
                # dispatcher sets it per spawn).
                token_ceiling=token_ceiling,
                # #1383: inherit the parent's shelf; a spawn whose
                # prompt differs from the parent's task text gets one
                # selector call of its own.
                shelf_selection=shelf_selection,
                parent_task_text=parent_task_text,
            )
            if on_event:
                on_event(
                    {
                        "type": "sub_agent_done",
                        "agent_id": agent_id,
                        "call_id": call_id,
                        "agent_type": defn.name,
                        "status": result["status"],
                        "turns": result["turns"],
                        # #1245: the sub's billed spend, so the chip can
                        # raise the session total mid-run (sub-agent calls
                        # never went through the parent loop's persist).
                        **(
                            {"cost_spent": result["cost_spent"]}
                            if result.get("cost_spent") is not None
                            else {}
                        ),
                        "duration_ms": int(
                            (time.monotonic() - _sub_t0) * 1000
                        ),
                        **({"note": result["note"]} if result.get("note") else {}),
                    }
                )
            return call_id, result

    results = await asyncio.gather(*(_one(c) for c in calls))
    return dict(results)
