"""Issue #181: prose tool lists must be derived from the schema sets, not
hand-maintained copies that drift."""
from backend.agent import loop, subagents, tools

import pytest


@pytest.fixture(autouse=True)
def _memory_on(tmp_path, monkeypatch):
    """Issue #169 (merged after #181 was written) made persistent memory
    opt-in with default OFF. The prose-drift guards assert memory tools
    appear in schemas and prose, which only holds once memory is enabled
    — mirror the #169 suite's config-isolation dance and turn it on."""
    monkeypatch.setenv("YAAH_CONFIG_PATH", str(tmp_path / "config.json"))
    import importlib

    from backend.agent import config

    saved = dict(vars(config))
    importlib.reload(config)
    config.save_config({"memory": {"enabled": True}})
    yield
    monkeypatch.delenv("YAAH_CONFIG_PATH")
    for key, value in saved.items():
        setattr(config, key, value)


# ------------------------------------------------------- shared helper

def test_tool_prose_list_basic():
    """tool_prose_list joins names into the 'You have tools: ...' sentence,
    with optional per-name annotations from the map."""
    line = tools.tool_prose_list(["bash", "read_file"], {})
    assert line == "You have tools: bash, read_file."
    line = tools.tool_prose_list(
        ["bash", "read_file"], {"bash": "shell commands"}
    )
    assert line == "You have tools: bash (shell commands), read_file."


def test_tool_prose_list_accepts_schema_dicts():
    """The helper also accepts schema dicts directly, so callers can pass
    the resolved schema list without pre-extracting names."""
    schemas = tools.get_schemas()
    line = tools.tool_prose_list(schemas, {})
    for s in schemas:
        assert s["function"]["name"] in line


# ----------------------------------------- sub-agent prose == resolution

def _prose_names(prompt: str) -> set[str]:
    """Extract the tool names named in the prompt's 'You have tools:' line.
    Tolerates annotations containing commas/parens (multi-line notes are
    flattened by the caller's prompt renderer)."""
    for ln in prompt.splitlines():
        if ln.startswith("You have tools: "):
            body = ln.removeprefix("You have tools: ").removesuffix(".")
            names = set()
            for part in body.split(", "):
                names.add(part.split(" (")[0])
            return names
    raise AssertionError("no 'You have tools:' line in prompt")


def _drop_annotation_overflow(names: set[str]) -> set[str]:
    """Annotation fragments that wrap across lines parse as bogus names
    (e.g. 'such as servers/ports or GUI checks)'); drop obvious ones."""
    return {n for n in names if n.replace("_", "").isalnum() and n}


def test_subagent_tool_sentence_matches_resolved_schemas():
    """#181 AC1: the tool sentence is generated from _resolve_tools —
    every resolved schema appears, and nothing else does."""
    for agent_name in ("general-purpose", "explore"):
        defn = subagents.get_agent_def(agent_name)
        prompt = subagents._sub_agent_system_prompt(defn, "")
        resolved = {
            s["function"]["name"]
            for s in subagents._resolve_tools(defn, workspace=None)
        }
        assert _prose_names(prompt) == resolved, agent_name


def test_explore_prompt_does_not_name_stripped_tools():
    """#181 AC2: explore's prompt no longer names tools its allowlist
    strips (write_file etc. used to be advertised). The shell IS in
    explore's set now (read-only git inspection), so the tools sentence
    must name it."""
    defn = subagents.get_agent_def("explore")
    prompt = subagents._sub_agent_system_prompt(defn, "")
    resolved = {
        s["function"]["name"]
        for s in subagents._resolve_tools(defn, workspace=None)
    }
    for tool in ("write_file", "edit_file", "create_file",
                 "delete_file", "move_file"):
        assert tool not in resolved  # sanity: really stripped
        assert tool not in prompt, tool
    line = next(ln for ln in prompt.splitlines()
                if ln.startswith("You have tools: "))
    assert "bash" in line
    # powershell is host-conditional (Windows-target schema only): on a
    # Linux CI host it is correctly absent from the sentence.
    if "powershell" in resolved:
        assert "powershell" in line


def test_general_purpose_prompt_mentions_every_resolved_tool():
    """#181 AC3: tools the sub-agent actually has (get_help, memory_*) are
    named in its prompt — no silent schema-only tools."""
    defn = subagents.get_agent_def("general-purpose")
    prompt = subagents._sub_agent_system_prompt(defn, "")
    resolved = {
        s["function"]["name"]
        for s in subagents._resolve_tools(defn, workspace=None)
    }
    prose = _prose_names(prompt)
    # search_conversation_history is ALWAYS_EXCLUDED for sub-agents (it
    # searches the parent's conversation); the others must resolve.
    assert {"get_help", "memory_save", "memory_read",
            "memory_search", "memory_delete"} <= resolved
    assert "search_conversation_history" not in resolved
    assert "search_conversation_history" not in prompt
    assert prose == resolved


# ------------------------------------------------ parent prose list

def test_parent_prose_names_match_its_schema_set():
    """#181 AC3 (parent side): every name in the parent's schema set
    appears in the rendered prose list (annotated or bare) — no more
    schema-without-mention drift like search_conversation_history.

    Sandbox tools live in the variance block (sandbox section) since #375
    — collect prose names from both the core "You have tools:" line and
    the sandbox section.
    """
    # #1315: the timer/goal tools are schema-gated on the chat's pinned
    # agent, so the drift guard compares the PINNED shape (the prose and
    # the schema set both carry them). The unpinned shape's twin invariant
    # (plain prose names nothing withheld) is pinned in the #1315 suite.
    prompt = loop._default_system_prompt("", pinned_agent=True)
    core_names = _prose_names(prompt)
    # Extract sandbox tool names from the sandbox section (lines that
    # start with "Boot with `sandbox_test`" etc.). The sandbox section
    # uses backtick-wrapped tool names.
    sandbox_names: set[str] = set()
    in_sandbox = False
    for line in prompt.splitlines():
        if line.startswith("# Windows Sandbox"):
            in_sandbox = True
            # Extract inline backtick names from the same line
            for part in line.split("`"):
                if len(part.split()) == 1 and part and "_" in part:
                    sandbox_names.add(part)
        elif in_sandbox and line.startswith("# "):
            in_sandbox = False
        elif in_sandbox:
            # Extract backtick-wrapped tool names from section bullets
            for part in line.split("`"):
                if len(part.split()) == 1 and part and "_" in part:
                    sandbox_names.add(part)
    all_names = core_names | sandbox_names
    schema_names = {
        s["function"]["name"] for s in tools.get_schemas()
    }
    # tools conditionally stripped (install_git) may be
    # absent from the schema set; everything present must be mentioned.
    missing = schema_names - _drop_annotation_overflow(all_names)
    assert not missing, missing


def test_parent_prose_mentions_no_phantom_tools():
    """Inverse drift guard: nothing in the parent prose line may lack a
    schema, except the bare conditional names (powershell on non-Windows
    test hosts, install_git)."""
    # #1315: the pinned shape - the prose must not name anything the
    # schema set lacks (the unpinned twin is pinned in the #1315 suite).
    prompt = loop._default_system_prompt("", pinned_agent=True)
    prose = _prose_names(prompt)
    schema_names = {
        s["function"]["name"] for s in tools.get_schemas()
    }
    allowed_extra = {"powershell", "install_git"}  # host-conditional
    phantom = _drop_annotation_overflow(prose) - schema_names - allowed_extra
    assert not phantom, phantom


def test_subagent_prose_line_mentions_nothing_outside_resolution():
    """Belt-and-braces for both built-ins at once: every name in the
    tools sentence resolves to a real schema (the general check in
    test_subagent_tool_sentence_matches_resolved_schemas already pins
    this; here we just assert explore's shell presence is consistent
    between its allowlist and its prose)."""
    for agent_name in ("general-purpose", "explore"):
        defn = subagents.get_agent_def(agent_name)
        prompt = subagents._sub_agent_system_prompt(defn, "")
        resolved = {
            s["function"]["name"]
            for s in subagents._resolve_tools(defn, workspace=None)
        }
        line = next(
            ln for ln in prompt.splitlines()
            if ln.startswith("You have tools: ")
        )
        for name in ("bash", "powershell"):
            assert (name in line) == (name in resolved), (agent_name, name)


# --------------------------------------- delegation policy single source

def test_delegation_policy_single_source():
    """#181 AC4: the delegation-policy guidance exists in exactly one
    source constant, interpolated into schema + help docs + index — the
    three copies must be textually equal to the constant."""
    from backend.agent.tools import DELEGATION_POLICY
    assert DELEGATION_POLICY in tools.SCHEMAS["spawn_agent"]["function"]["description"]
    assert DELEGATION_POLICY in tools.HELP_DOCS["spawn_agent"]
    assert DELEGATION_POLICY in subagents.index_for_prompt()


def test_fixed_core_teaches_the_mermaid_fence():
    """The chat UI draws a ```mermaid fence as a Pele diagram (PR #1140),
    but nothing in the agent's prompt or AGENTS.md used to say so - an
    agent asked to draw a flow chart hand-built SVG files instead. Pin
    the fixed-core guideline so the knowledge cannot silently drop."""
    prompt = loop._default_system_prompt("")
    assert "```mermaid fence" in prompt
    assert "themed diagram" in prompt
    # The no-raw-HTML boundary must stay explicit: chat renders no HTML.
    assert "Raw HTML is NOT rendered" in prompt
