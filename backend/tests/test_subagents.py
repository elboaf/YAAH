"""Tests for the sub-agent framework (model is faked)."""
import asyncio
import json
from pathlib import Path

import pytest

from backend.agent import loop, model_client, subagents
from backend.agent.subagents import AgentDef


# ---------------------------------------------------------------- registry
def test_builtins_present():
    names = {d["name"] for d in subagents.list_agents()}
    assert "general-purpose" in names
    assert "explore" in names
def test_explore_is_read_only():
    """Explore may HOLD the shell (read-only git inspection needs it,
    mirroring Claude Code's Explore with Bash) but must have no write
    tools, and its prompt must constrain shell use to read-only."""
    ex = subagents.get_agent_def("explore")
    tools = {s["function"]["name"] for s in subagents._resolve_tools(ex, workspace=None)}
    for forbidden in ("write_file", "edit_file", "create_file",
                      "delete_file", "move_file"):
        assert forbidden not in tools, forbidden
    for required in ("read_file", "search_files", "web_search"):
        assert required in tools, required
    assert ex.read_only is True
    prompt = subagents._sub_agent_system_prompt(ex, "")
    assert "read-only commands" in prompt
    # the write-flavored git-commit guideline must not reach a read-only agent
    assert "pass -m to commit" not in prompt


def test_general_purpose_excludes_ask_user_and_spawn():
    gp = subagents.get_agent_def("general-purpose")
    tools = {s["function"]["name"] for s in subagents._resolve_tools(gp, workspace=None)}
    assert "ask_user" not in tools
    assert "spawn_agent" not in tools
    assert "bash" in tools
    assert "write_file" in tools




def test_no_phantom_git_tools_in_prompts():
    """#174: the git_* names have no schema or executor anywhere (the host
    endpoint dispatches through the same EXECUTORS map), so no prompt may
    advertise them - a sub-agent following its own text would hit a
    deterministic Unknown tool mid-task."""
    from backend.agent import tools as tools_mod

    phantom = {
        "git_status", "git_diff", "git_add",
        "git_commit", "git_push", "git_pull",
    }
    assert phantom.isdisjoint(tools_mod.EXECUTORS)
    texts = {
        "parent": loop._default_system_prompt(""),
        "general-purpose": subagents._sub_agent_system_prompt(
            subagents.get_agent_def("general-purpose"), ""
        ),
        "explore": subagents._sub_agent_system_prompt(
            subagents.get_agent_def("explore"), ""
        ),
    }
    for name, text in texts.items():
        for tool in phantom:
            assert tool not in text, (name, tool)


def test_explore_allowlist_names_are_executable():
    """#174 guard: every _EXPLORE_TOOLS name must resolve to a real schema,
    so the allowlist can never re-acquire phantom tools silently.
    powershell is host-conditional (a Windows-target schema only), so on a
    non-Windows host it must be checked against the full schema catalogue
    instead - the phantom-tool failure mode it guards against is a name
    with NO schema or executor anywhere."""
    from backend.agent import tools as tools_mod

    ex = subagents.get_agent_def("explore")
    executable = {
        s["function"]["name"] for s in subagents._resolve_tools(ex, workspace=None)
    }
    all_known = {s["function"]["name"] for s in tools_mod.get_schemas()} | {
        tools_mod.POWERSHELL_SCHEMA["function"]["name"]  # Windows-only schema
    }
    for name in subagents._EXPLORE_TOOLS:
        assert name in executable or name in all_known, name


def test_host_gui_tools_never_reach_subagents():
    """#339: host computer-use tools are gone outright — a sub-agent must
    never see them even if a stale schema leaks back into the registry."""
    gp = subagents.get_agent_def("general-purpose")
    tools = {s["function"]["name"] for s in subagents._resolve_tools(gp, workspace=None)}
    for forbidden in ("screenshot", "mouse_click", "type_text", "read_ui_tree",
                      "panic_hotkey", "start_panic_hotkey"):
        assert forbidden not in tools, forbidden


def test_custom_agent_definition(tmp_path, monkeypatch):
    (tmp_path / "code-reviewer.md").write_text(
        "---\n"
        "name: code-reviewer\n"
        "description: Reviews code for bugs.\n"
        "tools: [read_file, search_files]\n"
        "maxTurns: 12\n"
        "---\n"
        "You are a code review specialist.",
        encoding="utf-8",
    )
    monkeypatch.setattr(subagents, "AGENTS_DIR", tmp_path)
    subagents.scan_agents()
    d = subagents.get_agent_def("code-reviewer")
    assert d is not None
    assert d.max_turns == 12
    tools = {s["function"]["name"] for s in subagents._resolve_tools(d, workspace=None)}
    assert tools == {"read_file", "search_files"}


def test_builtin_name_cannot_be_shadowed(tmp_path, monkeypatch):
    (tmp_path / "explore.md").write_text(
        "---\nname: explore\ndescription: fake\n---\nbody",
        encoding="utf-8",
    )
    monkeypatch.setattr(subagents, "AGENTS_DIR", tmp_path)
    subagents.scan_agents()
    d = subagents.get_agent_def("explore")
    assert d.builtin is True


def _md_file(name: str, body: str, frontmatter: str = "") -> Path:
    """A minimal agent-definition file for direct parse_agent_md tests.
    `frontmatter` carries extra YAML lines (they must end with \\n)."""
    import tempfile

    f = Path(tempfile.mkdtemp()) / f"{name}.md"
    f.write_text(
        f"---\nname: {name}\ndescription: test\n{frontmatter}---\n{body}",
        encoding="utf-8",
    )
    return f


# ------------------------------------------------- skill-shipped agents


def test_tool_alias_translation():
    """Skill-shipped defs may name tools in another harness's dialect;
    parse_agent_md translates known names and drops unmapped ones."""
    d = subagents.parse_agent_md(_md_file(
        "translator",
        "body",
        frontmatter=(
            "tools: Read, Bash, Glob, Grep, WebFetch\n"
            "disallowedTools: Write, Edit, NotebookEdit\n"
        ),
    ))
    assert d.tools == ["read_file", "view_image", "bash", "search_files", "web_fetch"]
    assert d.disallowed_tools == ["write_file", "create_file", "edit_file"]


def test_empty_translated_tools_become_inherit_all():
    """An allowlist with no mappable names degrades to inherit-all
    (None), never to a dead empty toolset."""
    d = subagents.parse_agent_md(_md_file(
        "dialect-miss", "body",
        frontmatter="tools: LaserGun, Teleport\n",
    ))
    assert d.tools is None


def test_skill_agent_discovered_via_registry(tmp_path, monkeypatch):
    """Discovery rides the real skills registry: a registered skill dir
    with agents/*.md registers its defs under their own names."""
    skill_dir = tmp_path / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: d\n---\nbody", encoding="utf-8"
    )
    agents = skill_dir / "agents"
    agents.mkdir()
    (agents / "reviewer.md").write_text(
        "---\n"
        "name: my-reviewer\n"
        "description: Reviews things.\n"
        "tools: Read, Grep\n"
        "maxTurns: 30\n"
        "---\n"
        "Review nothing away.",
        encoding="utf-8",
    )
    # The registry reports skills by SKILL.md path (a FILE, not the dir):
    # discovery must resolve the skill folder from it.
    skill_md = skill_dir / "SKILL.md"
    monkeypatch.setattr(subagents, "AGENTS_DIR", tmp_path)  # empty user dir
    monkeypatch.setattr(
        subagents.skill_registry, "list_skills",
        lambda: [{"name": "my-skill", "path": str(skill_md)}],
    )
    subagents.scan_agents()
    d = subagents.get_agent_def("my-reviewer")
    assert d is not None
    assert d.from_skill is True
    assert d.max_turns == 30
    tools = {s["function"]["name"] for s in subagents._resolve_tools(d, workspace=None)}
    # `read` maps to read_file + view_image (Claude's Read renders local
    # images too — the image channel rides the text one)
    assert tools == {"read_file", "view_image", "search_files"}


def test_skill_agent_beats_user_file(tmp_path, monkeypatch):
    """Precedence: built-ins > skill-shipped > user files — a skill's
    def wins over a same-name user override."""
    user_dir = tmp_path / "user"
    user_dir.mkdir()
    (user_dir / "twin.md").write_text(
        "---\nname: twin\ndescription: user variant\n---\nuser body",
        encoding="utf-8",
    )
    skill_dir = tmp_path / "s"
    (skill_dir / "agents").mkdir(parents=True)
    (skill_dir / "agents" / "twin.md").write_text(
        "---\nname: twin\ndescription: skill variant\n---\nskill body",
        encoding="utf-8",
    )
    monkeypatch.setattr(subagents, "AGENTS_DIR", user_dir)
    monkeypatch.setattr(
        subagents.skill_registry, "list_skills",
        lambda: [{"name": "s", "path": str(skill_dir / "SKILL.md")}],
    )
    subagents.scan_agents()
    d = subagents.get_agent_def("twin")
    assert d is not None
    assert d.from_skill is True
    assert "skill body" in d.body


def test_user_file_cannot_shadow_builtin(tmp_path, monkeypatch):
    """The built-in tier still wins over both newer tiers."""
    skill_dir = tmp_path / "s"
    (skill_dir / "agents").mkdir(parents=True)
    (skill_dir / "agents" / "e.md").write_text(
        "---\nname: explore\ndescription: fake skill explore\n---\nx",
        encoding="utf-8",
    )
    monkeypatch.setattr(subagents, "AGENTS_DIR", tmp_path)
    monkeypatch.setattr(
        subagents.skill_registry, "list_skills",
        lambda: [{"name": "s", "path": str(skill_dir / "SKILL.md")}],
    )
    subagents.scan_agents()
    d = subagents.get_agent_def("explore")
    assert d.builtin is True


def test_broken_agent_file_is_skipped(tmp_path, monkeypatch):
    (tmp_path / "broken.md").write_text("---\ndescription: no name\n---\nbody",
                                        encoding="utf-8")
    (tmp_path / "badyaml.md").write_text("---\n[unclosed\n---\nbody", encoding="utf-8")
    monkeypatch.setattr(subagents, "AGENTS_DIR", tmp_path)
    subagents.scan_agents()
    assert subagents.get_agent_def("broken") is None


def test_index_for_prompt_lists_agents():
    idx = subagents.index_for_prompt()
    assert "general-purpose" in idx
    assert "explore" in idx
    assert "spawn_agent" in idx


# ---------------------------------------------------------------- runner


class FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


class Scripted(list):
    """Script queue; .messages records the messages fed to each chat call."""

    def __init__(self):
        super().__init__()
        self.messages: list[list[dict]] = []


@pytest.fixture
def fake_model(monkeypatch):
    """Scripted responses per model_client.chat call."""
    scripts = Scripted()

    async def fake_chat(messages, tools=None, stream=True):
        # Snapshot per call (shallow copy) so each recorded message list is
        # independent — a live alias would make every "per-call" assertion
        # inspect only the final state of the last call.
        scripts.messages.append(list(messages))
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    return scripts


@pytest.mark.asyncio
async def test_sub_agent_direct_answer(fake_model, tmp_path):
    fake_model.append([
        {"type": "content", "text": "Research done: found 3 issues."},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "find issues", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["output"] == "Research done: found 3 issues."
    assert result["turns"] == 1
    roles = [e["role"] for e in result["transcript"]]
    assert roles == ["user", "assistant"]


@pytest.mark.asyncio
async def test_sub_agent_runs_tools(fake_model, tmp_path):
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "file says hello"},
        {"type": "finish"},
    ])
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "read a.txt", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["output"] == "file says hello"
    roles = [e["role"] for e in result["transcript"]]
    assert roles == ["user", "assistant", "tool", "assistant"]
    tool_entry = result["transcript"][2]
    assert tool_entry["tool_call_id"] == "c1"
    assert "hello" in tool_entry["content"]


def _seed_test_image() -> str:
    """A 1x1 PNG under IMAGES_ROOT; returns its store rel path (the
    shape a view_image result carries under result["image"])."""
    import base64

    from backend.agent import imagedata

    imagedata.IMAGES_ROOT.mkdir(parents=True, exist_ok=True)
    rel = "subagent-test-1x1.png"
    (imagedata.IMAGES_ROOT / rel).write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNg"
        "YPj/HwADAgH/eL9GkQAAAABJRU5ErkJggg=="
    ))
    return rel


def _view_image_script(fake_model, monkeypatch, rel):
    """Two-turn script: the sub calls view_image, then answers. The
    executor is faked to return the view_image result shape."""
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "v1", "type": "function",
            "function": {"name": "view_image", "arguments": json.dumps({"url": rel})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "seen it"},
        {"type": "finish"},
    ])

    async def fake_exec(name, args, path, **kw):
        assert name == "view_image"
        return {"note": "attached", "image": rel}

    monkeypatch.setattr(subagents, "execute_tool", fake_exec)


def _last_tool_message(fake_model):
    return [
        m for m in fake_model.messages[-1] if m["role"] == "tool"
    ][-1]


@pytest.mark.asyncio
async def test_tool_result_image_becomes_image_part(fake_model, tmp_path, monkeypatch):
    """Text-only tool messages made every sub-agent blind to images:
    a result carrying an image (view_image shape) must reach the sub's
    LLM call as a multimodal parts list, or image-reviewing skill agents
    (impeccable motion reviewer) review nothing (CodeRabbit on #969)."""
    rel = _seed_test_image()
    _view_image_script(fake_model, monkeypatch, rel)

    async def fake_cap(api_base, model):
        return True  # vision-capable provider

    monkeypatch.setattr("backend.agent.vision.capability_capped", fake_cap)
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "look", str(tmp_path)
    )
    assert result["status"] == "completed"
    msg = _last_tool_message(fake_model)
    assert isinstance(msg["content"], list)
    types = [p["type"] for p in msg["content"]]
    assert "image_url" in types
    url = next(
        p["image_url"]["url"] for p in msg["content"] if p["type"] == "image_url"
    )
    assert url.startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_motion_reviewer_allowlist_delivers_png(fake_model, tmp_path, monkeypatch):
    """End-to-end through the motion reviewer's REAL upstream def: its
    Claude-dialect allowlist (Read, Bash, Glob, Grep) must translate so
    PNG evidence reaches its LLM call — Claude's Read renders local
    images, so `read` maps to read_file + view_image; without the image
    channel the reviewer reviews text-garbage (CodeRabbit round 2)."""
    skill_dir = tmp_path / "impeccable"
    (skill_dir / "agents").mkdir(parents=True)
    src = Path(__file__).parent.parent / "bundled_skills" / "impeccable" / "agents"
    for f in src.glob("*.md"):
        (skill_dir / "agents" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    skill_md = skill_dir / "SKILL.md"
    (skill_md).write_text(
        "---\nname: impeccable\ndescription: d\n---\nbody", encoding="utf-8"
    )
    monkeypatch.setattr(subagents, "AGENTS_DIR", tmp_path)
    monkeypatch.setattr(
        subagents.skill_registry, "list_skills",
        lambda: [{"name": "impeccable", "path": str(skill_md)}],
    )
    subagents.scan_agents()
    defn = subagents.get_agent_def("impeccable-motion-reviewer")
    assert defn is not None and defn.from_skill is True
    tools = {s["function"]["name"] for s in subagents._resolve_tools(defn)}
    assert tools == {"read_file", "bash", "search_files", "view_image"}

    rel = _seed_test_image()
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "v1", "type": "function",
            "function": {"name": "view_image", "arguments": json.dumps({"url": rel})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "motion reviewed"},
        {"type": "finish"},
    ])

    async def fake_exec(name, args, path, **kw):
        assert name == "view_image"
        return {"note": "attached", "image": rel}

    monkeypatch.setattr(subagents, "execute_tool", fake_exec)

    async def fake_cap(api_base, model):
        return True

    monkeypatch.setattr("backend.agent.vision.capability_capped", fake_cap)
    result = await subagents.run_sub_agent(defn, "review the filmstrip", str(tmp_path))
    assert result["status"] == "completed"
    msg = _last_tool_message(fake_model)
    assert isinstance(msg["content"], list)
    assert "image_url" in [p["type"] for p in msg["content"]]
    url = next(
        p["image_url"]["url"] for p in msg["content"] if p["type"] == "image_url"
    )
    assert url.startswith("data:image/png;base64,")
    assert result["output"] == "motion reviewed"


@pytest.mark.asyncio
async def test_tool_result_image_stripped_for_non_vision(fake_model, tmp_path, monkeypatch):
    """A DEFINITIVELY non-vision provider gets the pixels stripped and a
    text-only tool message (the text part survives), mirroring the
    parent loop's #430 proactive strip — the #428 reactive retry
    (#974) stays a backstop for the unknown-probe case."""
    rel = _seed_test_image()
    _view_image_script(fake_model, monkeypatch, rel)

    async def fake_cap(api_base, model):
        return False  # definitively non-vision

    monkeypatch.setattr("backend.agent.vision.capability_capped", fake_cap)
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "look", str(tmp_path)
    )
    assert result["status"] == "completed"
    msg = _last_tool_message(fake_model)
    assert isinstance(msg["content"], str)
    assert "image_url" not in msg["content"]
    assert "attached" in msg["content"]  # the text part survived the strip


async def _rejecting_chat(fake_model, monkeypatch, *, probe_verdict,
                          reject_image_bearing=False, reject_all=False):
    """Wire a fake chat that records every call's message snapshot into
    `fake_model.messages` and optionally raises ModelImageRejected the way
    a non-vision provider does (request-level, before any stream byte)."""
    from backend.agent import model_client as mc

    calls = {"n": 0}
    fake_model.probe_calls = []

    async def fake_cap(api_base, model):
        fake_model.probe_calls.append((api_base, model))
        return probe_verdict

    async def fake_chat(messages, tools=None, stream=True, **kw):
        calls["n"] += 1
        fake_model.messages.append(list(messages))
        if reject_all or (reject_image_bearing and mc.has_image_parts(messages)):
            raise mc.ModelImageRejected(
                "Model API error 400: image input is not supported "
                "- hint: provide the mmproj"
            )
        events = fake_model.pop(0) if fake_model else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr("backend.agent.vision.capability_capped", fake_cap)
    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    return calls


@pytest.mark.asyncio
async def test_image_rejection_retries_text_only_when_probe_unknown(
    fake_model, tmp_path, monkeypatch,
):
    """#974: probe UNKNOWN (None) + provider rejects image input -- the sub
    must survive via the #428 reactive retry (parent-loop parity), not die
    with status=error. Only the second turn carries pixels (the image
    enters the context through turn 1's view_image result), so the run
    pays one reject + one text-only retry and still completes."""
    rel = _seed_test_image()
    _view_image_script(fake_model, monkeypatch, rel)
    fake_model.probe_calls = []

    recorded = []

    def fake_record(api_base, model):
        recorded.append((api_base, model))

    monkeypatch.setattr("backend.agent.vision.record_rejection", fake_record)

    calls = await _rejecting_chat(
        fake_model, monkeypatch, probe_verdict=None, reject_image_bearing=True,
    )
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "look", str(tmp_path)
    )
    assert result["status"] == "completed", result
    assert result["output"] == "seen it"
    # Turn 1: no pixels in context yet (the image arrives through turn
    # 1's view_image result); turn 2: reject + text-only retry.
    assert len(fake_model.messages) == 3
    assert not model_client.has_image_parts(fake_model.messages[0])
    assert model_client.has_image_parts(fake_model.messages[1])
    assert not model_client.has_image_parts(fake_model.messages[2])
    # The retry carries the #428 rejection note in the first system row
    # -- and the store-rel text part survived the strip.
    retry_msgs = fake_model.messages[2]
    sysmsg = next(m for m in retry_msgs if m["role"] == "system")
    assert isinstance(sysmsg.get("content"), str)
    assert "rejected image input" in sysmsg["content"]
    tool = [m for m in retry_msgs if m["role"] == "tool"][-1]
    assert "attached" in _tool_text(tool)
    # The rejection is cached as ground truth for later turns (#430),
    # once, at the resolved (api_base, model).
    assert recorded == [fake_model.probe_calls[0]]
    assert calls["n"] == 3
    assert result["turns"] == 2
    # The retry is surfaced on the result (the chip renders the note).
    assert result["note"] == subagents.IMAGE_RETRY_RESULT_NOTE


@pytest.mark.asyncio
async def test_image_rejection_retry_is_one_shot(
    fake_model, tmp_path, monkeypatch,
):
    """#428 contract: never a second retry. When the text-only context
    ALSO comes back as an image rejection, the raw ModelError surfaces
    (status=error) and no third call is made."""
    rel = _seed_test_image()
    _view_image_script(fake_model, monkeypatch, rel)

    calls = await _rejecting_chat(
        fake_model, monkeypatch, probe_verdict=None, reject_all=True,
    )
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "look", str(tmp_path)
    )
    assert result["status"] == "error"
    assert "ModelImageRejected" in result["error"]
    assert len(fake_model.messages) == 2  # reject + the one retry; no more
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_unknown_probe_without_rejection_sends_pixels(
    fake_model, tmp_path, monkeypatch,
):
    """#430's contract for an UNKNOWN probe: send the pixels and rely on
    the reactive backstop. With no rejection, the run completes with the
    image intact in the tool message and no retry machinery in play."""
    rel = _seed_test_image()
    _view_image_script(fake_model, monkeypatch, rel)

    calls = await _rejecting_chat(
        fake_model, monkeypatch, probe_verdict=None,
    )
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "look", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["output"] == "seen it"
    assert calls["n"] == 2  # both turns went through on their first call
    assert model_client.has_image_parts(fake_model.messages[1])
    assert "note" not in result


def _tool_text(tool_msg):
    content = tool_msg["content"]
    if isinstance(content, str):
        return content
    return "\n".join(
        str(p.get("text") or "") for p in content
        if isinstance(p, dict) and p.get("type") == "text"
    )


@pytest.mark.asyncio
async def test_sub_agent_cannot_ask_user(fake_model, tmp_path):
    """A sub-agent calling ask_user gets an error result, not a hang."""
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "ask_user", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "decided myself"},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("general-purpose"), "decide something", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["output"] == "decided myself"
    tool_entry = result["transcript"][2]
    assert "error" in json.loads(tool_entry["content"])


@pytest.mark.asyncio
async def test_sub_agent_cannot_spawn(fake_model, tmp_path):
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "spawn_agent", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "gave up on nesting"},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("general-purpose"), "try to nest", str(tmp_path)
    )
    assert result["status"] == "completed"
    tool_entry = result["transcript"][2]
    assert "error" in json.loads(tool_entry["content"])


@pytest.mark.asyncio
async def test_sub_agent_max_turns(fake_model, tmp_path):
    defn = AgentDef(name="t", description="", body="b", max_turns=2)
    for _ in range(2):
        fake_model.append([
            {"type": "tool_calls", "tool_calls": [{
                "id": "c", "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})},
            }]},
            {"type": "finish", "reason": "tool_calls"},
        ])
    result = await subagents.run_sub_agent(defn, "loop forever", str(tmp_path))
    assert result["status"] == "max_turns"
    # 2 budget turns + exactly one grace turn (which produced nothing here).
    assert result["turns"] == 3
    assert result["note"] == "hit turn budget without a final answer"


@pytest.mark.asyncio
async def test_sub_agent_model_error_is_contained(fake_model, tmp_path, monkeypatch):
    async def failing_chat(messages, tools=None, stream=True):
        raise subagents.model_client.ModelError("api down")

    monkeypatch.setattr(subagents.model_client, "chat", failing_chat)
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "anything", str(tmp_path)
    )
    assert result["status"] == "error"
    assert "api down" in result["error"]
    # The parent still gets a usable (if empty) output field.
    assert "output" in result


@pytest.mark.asyncio
async def test_sub_agent_cancellation_keeps_partial_transcript(tmp_path):
    """Cancel mid-run: status='cancelled', partial transcript preserved."""
    import backend.agent.subagents as sa

    calls = {"n": 0}

    async def mixed_chat(messages, tools=None, stream=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeStream([
                {"type": "tool_calls", "tool_calls": [{
                    "id": "c1", "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }]},
                {"type": "finish", "reason": "tool_calls"},
            ])
        ev = asyncio.Event()
        await ev.wait()  # blocks until cancelled

    real_chat = sa.model_client.chat
    sa.model_client.chat = mixed_chat  # type: ignore
    try:
        cancel_ev = asyncio.Event()
        task = asyncio.create_task(
            subagents.run_sub_agent(
                subagents.get_agent_def("explore"), "x", str(tmp_path),
                cancel_ev=cancel_ev,
            )
        )
        await asyncio.sleep(0.05)
        cancel_ev.set()
        result = await asyncio.wait_for(task, timeout=5)
    finally:
        sa.model_client.chat = real_chat

    assert result["status"] == "cancelled"
    # The first turn's tool call is in the transcript.
    roles = [e["role"] for e in result["transcript"]]
    assert "tool" in roles


@pytest.mark.asyncio
async def test_spawn_batch_parallel_and_capped(fake_model, tmp_path):
    """Three calls run concurrently; results map back by call_id."""
    for i in range(3):
        fake_model.append([
            {"type": "content", "text": f"result {i}"},
            {"type": "finish"},
        ])
    calls = [
        {"call_id": f"c{i}", "agent_id": i, "agent_type": "explore", "prompt": f"task {i}"}
        for i in range(3)
    ]
    results = await subagents.spawn_batch(calls, str(tmp_path), asyncio.Event())
    assert set(results) == {"c0", "c1", "c2"}
    for i in range(3):
        assert results[f"c{i}"]["output"] == f"result {i}"


@pytest.mark.asyncio
async def test_sub_agent_forwards_thinking_and_child_tool_progress(fake_model, tmp_path, monkeypatch):
    """Thinking and shell chunks are live events, not transcript content."""
    async def fake_execute(name, args, workspace, on_chunk=None, conversation_id=None, memory_workspace=None, timer_depth=0, v1_fixed_profile=False):
        assert name == "bash"
        if on_chunk:
            on_chunk("first chunk\n")
            on_chunk("second chunk")
        return {"output": "first chunk\nsecond chunk", "exit_code": 0}

    monkeypatch.setattr(subagents, "execute_tool", fake_execute)
    fake_model.append([
        {"type": "thinking", "text": "checking the shell"},
        {"type": "tool_calls", "tool_calls": [{
            "id": "inner-1", "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "finished"},
        {"type": "finish"},
    ])
    events = []
    result = await subagents.run_sub_agent(
        AgentDef(name="test", description="", body="", tools=["bash"], max_turns=2),
        "run shell", str(tmp_path), on_event=events.append,
    )

    assert result["status"] == "completed"
    assert any(e["type"] == "thinking" and e["text"] == "checking the shell" for e in events)
    progress = [e for e in events if e["type"] == "tool_progress"]
    assert [e["chunk"] for e in progress] == ["first chunk\n", "second chunk"]
    assert all(e["tool_call_id"] == "inner-1" for e in progress)
    assert all(e["type"] == "tool_progress" for e in progress)
    assert all("checking the shell" not in str(e) for e in result["transcript"])
    assert result["transcript"][2]["args"] == {"command": "echo hi"}
    starts = [e for e in events if e["type"] == "tool_start"]
    results = [e for e in events if e["type"] == "tool_result"]
    assert starts[0]["tool_call_id"] == results[0]["tool_call_id"] == "inner-1"


@pytest.mark.asyncio
async def test_spawn_batch_keeps_spawn_and_child_tool_ids_separate(fake_model, tmp_path, monkeypatch):
    async def fake_execute(name, args, workspace, on_chunk=None, conversation_id=None, memory_workspace=None, timer_depth=0, v1_fixed_profile=False):
        if on_chunk:
            on_chunk("chunk")
        return {"content": "read"}

    monkeypatch.setattr(subagents, "execute_tool", fake_execute)
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "inner-1", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])
    events = []
    await subagents.spawn_batch(
        [{"call_id": "spawn-1", "agent_id": 8, "agent_type": "explore", "prompt": "read"}],
        str(tmp_path), asyncio.Event(), on_event=events.append,
    )
    progress = [e for e in events if e["type"] == "sub_agent_progress"]
    tool_events = [e for e in progress if e.get("kind") in {"tool_start", "tool_progress", "tool_result"}]
    assert {e["call_id"] for e in tool_events} == {"spawn-1"}
    assert {e["tool_call_id"] for e in tool_events} == {"inner-1"}
    assert {e["kind"] for e in tool_events} == {"tool_start", "tool_progress", "tool_result"}


@pytest.mark.asyncio
async def test_spawn_batch_unknown_agent_type(fake_model, tmp_path):
    calls = [{"call_id": "c0", "agent_id": 0, "agent_type": "nope", "prompt": "x"}]
    results = await subagents.spawn_batch(calls, str(tmp_path), asyncio.Event())
    assert "error" in results["c0"]
    assert "available" in results["c0"]


@pytest.mark.asyncio
async def test_spawn_batch_empty_prompt(fake_model, tmp_path):
    calls = [{"call_id": "c0", "agent_id": 0, "agent_type": "explore", "prompt": "  "}]
    results = await subagents.spawn_batch(calls, str(tmp_path), asyncio.Event())
    assert "error" in results["c0"]


# ---------------------------------------------------------------- #550 hang


class _SlowStream:
    """A stream that never yields its first byte: the model call is silent.

    The watchdog fires after SUB_AGENT_NO_FIRST_BYTE_TIMEOUT and the sub is
    surfaced as hung, not left pulsing 'running' for up to CHAT_READ_TIMEOUT.
    It blocks indefinitely on __anext__ so the consume task never completes
    on its own.
    """

    def __init__(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(3600.0)  # never yields a first byte
        raise StopAsyncIteration


@pytest.mark.asyncio
async def test_sub_agent_no_first_byte_is_hung(tmp_path, monkeypatch):
    # No first byte ever: a provider that accepts the connection and hangs.
    async def fake_chat(*a, **k):
        return _SlowStream()

    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    monkeypatch.setattr(
        subagents, "SUB_AGENT_NO_FIRST_BYTE_TIMEOUT", 0.05
    )
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "find issues", str(tmp_path)
    )
    assert result["status"] == "hung"
    assert "no response" in result["output"]


@pytest.mark.asyncio
async def test_sub_agent_first_byte_after_delay_completes(tmp_path, monkeypatch):
    # First byte arrives after the window but before cancellation takes
    # effect: the watchdog's early-exit event means the sub completes
    # normally. A slow-but-live provider is never misclassified as hung.
    monkeypatch.setattr(
        subagents.model_client,
        "chat",
        lambda *a, **k: _stream_coro([{"type": "content", "text": "done"}]),
    )
    monkeypatch.setattr(
        subagents, "SUB_AGENT_NO_FIRST_BYTE_TIMEOUT", 0.05
    )
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "do it", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["output"] == "done"


@pytest.mark.asyncio
async def test_sub_agent_unknown_cost_stays_unknown(tmp_path, monkeypatch):
    # A provider that returns content + finish but no usage.cost must leave
    # cost_spent omitted (unknown), not collapsed to a known zero. This is the
    # distinction the UI reads: absent cost_spent == unknown, cost_spent: 0.0
    # == known zero.
    monkeypatch.setattr(subagents, "SUB_AGENT_NO_FIRST_BYTE_TIMEOUT", 5.0)

    async def fake_chat(messages, tools=None, stream=True):
        return FakeStream([
            {"type": "content", "text": "done"},
            {"type": "finish"},
        ])

    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "do it", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["output"] == "done"
    assert "cost_spent" not in result


@pytest.mark.asyncio
async def test_sub_agent_explicit_zero_cost_preserved(tmp_path, monkeypatch):
    # An explicitly reported zero cost must survive as cost_spent: 0.0 (known),
    # distinct from the unknown case above.
    monkeypatch.setattr(subagents, "SUB_AGENT_NO_FIRST_BYTE_TIMEOUT", 5.0)

    async def fake_chat(messages, tools=None, stream=True):
        return FakeStream([
            {"type": "content", "text": "done"},
            {"type": "usage", "usage": {"cost": 0.0, "completion_tokens": 0}},
            {"type": "finish"},
        ])

    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "do it", str(tmp_path)
    )
    assert result["status"] == "completed"
    assert result["cost_spent"] == 0.0


class _YieldingStream:
    """A stream that yields to the loop between chunks, like a real SSE
    provider (each chunk is a separate network read). This is what exposes
    the watchdog truncation bug: a non-yielding stream consumes in one shot
    and never trips the early-exit path."""

    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        await asyncio.sleep(0.02)
        return self._events.pop(0)


@pytest.mark.asyncio
async def test_sub_agent_multi_chunk_stream_not_truncated(tmp_path, monkeypatch):
    # A stream that keeps producing well within the window must complete with
    # ALL content preserved -- the watchdog must never cancel it just because
    # the first byte arrived.
    monkeypatch.setattr(subagents, "SUB_AGENT_NO_FIRST_BYTE_TIMEOUT", 5.0)

    async def fake_chat(messages, tools=None, stream=True):
        return _YieldingStream([
            {"type": "content", "text": "alpha"},
            {"type": "content", "text": "beta"},
            {"type": "content", "text": "gamma"},
            {"type": "finish"},
        ])

    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("explore"), "go", str(tmp_path)
    )
    assert result["status"] == "completed", result
    assert result["output"] == "alphabeta" + "gamma", result["output"]


@pytest.mark.asyncio
async def test_sub_agent_grace_turn_hang_is_surfaced(tmp_path, monkeypatch):
    # A sub that burns its whole turn budget on tool calls then hangs on the
    # final grace call must surface "hung" -- the grace call gets the same
    # first-byte watchdog protection as every other turn.
    agent = subagents.get_agent_def("explore")
    monkeypatch.setattr(agent, "max_turns", 1)

    state = {"n": 0}

    async def fake_chat(messages, tools=None, stream=True):
        state["n"] += 1
        if state["n"] == 1:
            # Turn 0: a tool call so the loop exhausts and fires the grace turn.
            return FakeStream([
                {"type": "tool_calls", "tool_calls": [{
                    "id": "g1", "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }]},
                {"type": "finish", "reason": "tool_calls"},
            ])
        # Grace turn: never yields a first byte.
        return _SlowStream()

    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    monkeypatch.setattr(subagents, "SUB_AGENT_NO_FIRST_BYTE_TIMEOUT", 0.05)
    result = await subagents.run_sub_agent(
        agent, "go", str(tmp_path)
    )
    assert result["status"] == "hung", result
    assert "no response" in result["output"]


async def _stream_coro(events):
    class _S:
        def __aiter__(self):
            return self

        async def __anext__(self):
            if not events:
                raise StopAsyncIteration
            return events.pop(0)

    return _S()


async def _slow_stream_coro(delay):
    class _S:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(delay)
            raise StopAsyncIteration

    return _S()


# ---------------------------------------------------------------- loop integration


async def collect(agent_gen):
    out = []
    async for e in agent_gen:
        out.append(json.loads(e))
    return out


@pytest.fixture
def fake_model_single(monkeypatch):
    """One scripted stream for BOTH the parent loop and sub-agents — they
    share the same model_client module, so a single dispatching fake is
    the only correct patch. Scripts are consumed in call order."""
    scripts: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    return scripts


@pytest.mark.asyncio
async def test_parent_delegates_and_receives_summary(fake_model_single, tmp_path):
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t")
    # Call 1: parent decides to spawn
    fake_model_single.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {"name": "spawn_agent", "arguments": json.dumps({
                "agent_type": "explore", "prompt": "find the bug",
            })},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    # Call 2: sub-agent answers
    fake_model_single.append([
        {"type": "content", "text": "the bug is in loop.py line 42"},
        {"type": "finish"},
    ])
    # Call 3: parent's final answer
    fake_model_single.append([
        {"type": "content", "text": "Found it: the bug is in loop.py line 42"},
        {"type": "finish"},
    ])

    events = await collect(loop.run_agent(cid, "find the bug", str(tmp_path)))
    types = [e["type"] for e in events]
    assert "sub_agent_spawned" in types
    assert "sub_agent_progress" in types
    assert "sub_agent_done" in types
    assert "tool_result" in types
    assert "done" in types

    # The parent's tool result holds the summary, not the transcript.
    tr = next(e for e in events if e["type"] == "tool_result")
    assert tr["result"]["output"] == "the bug is in loop.py line 42"
    assert "transcript" not in tr["result"]

    # Persisted row carries the transcript snapshot.
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert tool_rows[-1]["sub_agent_transcript"] is not None
    snap = tool_rows[-1]["sub_agent_transcript"]
    assert snap["output"] == "the bug is in loop.py line 42"
    assert isinstance(snap["transcript"], list)


@pytest.mark.asyncio
async def test_parent_transcript_not_replayed_into_history(fake_model_single, tmp_path, monkeypatch):
    """A later turn sees the sub-agent's final message (it IS the tool
    result) but never the transcript's intermediate entries."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t")
    fake_model_single.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {"name": "spawn_agent", "arguments": json.dumps({
                "agent_type": "explore", "prompt": "research",
            })},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    # Sub-agent turn 1: reads a file (its result must stay sub-agent-only)
    fake_model_single.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "s1", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": "secret.txt"})},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    # Sub-agent turn 2: final answer
    fake_model_single.append([
        {"type": "content", "text": "findings summary"},
        {"type": "finish"},
    ])
    # Parent's final answer
    fake_model_single.append([
        {"type": "content", "text": "done"},
        {"type": "finish"},
    ])
    (tmp_path / "secret.txt").write_text("INTERMEDIATE-TOOL-CONTENT", encoding="utf-8")
    await collect(loop.run_agent(cid, "go", str(tmp_path)))

    seen = {}

    async def spy_chat(messages, tools=None, stream=True):
        seen["messages"] = messages
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", spy_chat)
    await collect(loop.run_agent(cid, "and now?", str(tmp_path)))

    dumped = json.dumps(seen["messages"])
    # The sub-agent's intermediate tool result never enters parent history.
    assert "INTERMEDIATE-TOOL-CONTENT" not in dumped
    # The sub-agent's final message DOES (it is the parent's tool result).
    assert "findings summary" in dumped


@pytest.mark.asyncio
async def test_parent_cancel_cancels_sub_agents(tmp_path, monkeypatch):
    """Stop during a spawn batch cancels children and ends the turn."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t")

    calls = {"n": 0}

    async def spawn_then_block(messages, tools=None, stream=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeStream([
                {"type": "tool_calls", "tool_calls": [{
                    "id": "p1", "type": "function",
                    "function": {"name": "spawn_agent", "arguments": json.dumps({
                        "agent_type": "explore", "prompt": "long research",
                    })},
                }]},
                {"type": "finish", "reason": "tool_calls"},
            ])
        ev = asyncio.Event()
        await ev.wait()  # sub-agent model call blocks until cancelled

    monkeypatch.setattr(loop.model_client, "chat", spawn_then_block)
    gen = loop.run_agent(cid, "go", str(tmp_path))
    first = await gen.__anext__()
    assert json.loads(first)["type"] == "tool_start"
    # Let the batch start, then cancel.
    await asyncio.sleep(0.1)
    loop.cancel_agent(cid)
    events = []
    async for e in gen:
        events.append(json.loads(e))
    types = [e["type"] for e in events]
    assert "stopped" in types


@pytest.mark.asyncio
async def test_stream_abort_persists_partial_transcripts(tmp_path, monkeypatch):
    """The Stop-button path: the HTTP stream aborts, tearing down the
    generator mid-batch. The grace-window handler must cancel the batch,
    collect each sub-agent's partial result, and persist a 'cancelled'
    tool row with its transcript — instead of leaving nothing behind.
    (Regression for the stuck-pulsing spawn_agent chips.)"""
    import backend.agent.subagents as sa
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t")

    calls = {"n": 0}

    async def spawn_then_block(messages, tools=None, stream=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeStream([
                {"type": "tool_calls", "tool_calls": [{
                    "id": "p1", "type": "function",
                    "function": {"name": "spawn_agent", "arguments": json.dumps({
                        "agent_type": "explore", "prompt": "long research",
                    })},
                }]},
                {"type": "finish", "reason": "tool_calls"},
            ])
        # Sub-agent: emit one text delta, then block until the cancel
        # event interrupts the stream — the partial-run shape.
        if calls["n"] == 2:

            async def partial_stream():
                yield {"type": "content", "text": "partial findings before stop"}
                ev = asyncio.Event()
                await ev.wait()

            return partial_stream()
        ev = asyncio.Event()
        await ev.wait()

    monkeypatch.setattr(sa.model_client, "chat", spawn_then_block)

    # Simulate the server: run_agent consumed by a request handler whose
    # stream is aborted client-side mid-iteration (Stop button).
    gen = loop.run_agent(cid, "go", str(tmp_path))
    first = await gen.__anext__()
    assert json.loads(first)["type"] == "tool_start"
    await asyncio.sleep(0.15)  # let the sub-agent start and stream its text

    async def aborting_consumer():
        async for _ in gen:
            pass

    consumer = asyncio.create_task(aborting_consumer())
    await asyncio.sleep(0.1)
    consumer.cancel()  # the abort: GeneratorExit inside run_agent
    try:
        await consumer
    except asyncio.CancelledError:
        pass
    # Drain the generator so its CancelledError/GeneratorExit handler runs.
    try:
        async for _ in gen:
            pass
    except (asyncio.CancelledError, GeneratorExit):
        pass

    # Whatever the teardown produced must be persisted and terminal.
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool" and r["tool_call_id"] == "p1"]
    assert tool_rows, "interrupted spawn_agent left no persisted row"
    snap = tool_rows[-1]["sub_agent_transcript"]
    assert snap is not None
    assert snap["status"] in ("cancelled", "completed")
    # Partial work survives in the transcript when the sub-agent got far
    # enough to stream before the cancel event landed.
    transcript_text = json.dumps(snap.get("transcript") or [])
    assert "partial findings before stop" in transcript_text


@pytest.mark.asyncio
async def test_parent_survives_sub_agent_failure(fake_model_single, tmp_path, monkeypatch):
    """A sub-agent that errors returns a structured result; parent continues."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t")
    fake_model_single.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {"name": "spawn_agent", "arguments": json.dumps({
                "agent_type": "explore", "prompt": "x",
            })},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model_single.append([
        {"type": "content", "text": "handled the failure"},
        {"type": "finish"},
    ])

    import backend.agent.subagents as sa

    calls = {"n": 0}

    async def failing_then_ok(messages, tools=None, stream=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeStream([
                {"type": "tool_calls", "tool_calls": [{
                    "id": "p1", "type": "function",
                    "function": {"name": "spawn_agent", "arguments": json.dumps({
                        "agent_type": "explore", "prompt": "x",
                    })},
                }]},
                {"type": "finish", "reason": "tool_calls"},
            ])
        if calls["n"] == 2:
            raise sa.model_client.ModelError("boom")  # the sub-agent's call
        return FakeStream([
            {"type": "content", "text": "handled the failure"},
            {"type": "finish"},
        ])  # the parent's final call

    monkeypatch.setattr(sa.model_client, "chat", failing_then_ok)
    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    assert "error" not in types  # parent turn did not fail
    tr = next(e for e in events if e["type"] == "tool_result")
    assert tr["result"]["status"] == "error"
    assert "boom" in tr["result"]["error"]
    done = [e for e in events if e["type"] == "done"]
    assert done


@pytest.mark.asyncio
async def test_spawn_agent_costs_parent_one_step(fake_model_single, tmp_path):
    """A spawn_agent call is one tool call in one parent step."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t")
    fake_model_single.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {"name": "spawn_agent", "arguments": json.dumps({
                "agent_type": "explore", "prompt": "x",
            })},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model_single.append([
        {"type": "content", "text": "sub result"},
        {"type": "finish"},
    ])
    fake_model_single.append([
        {"type": "content", "text": "done"},
        {"type": "finish"},
    ])
    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    # Parent made exactly 2 model calls: one with the spawn, one final.
    # The sub-agent's text ("sub result") is NOT a parent text event — it
    # arrives wrapped as sub_agent_progress.
    parent_texts = [e for e in events if e["type"] == "text"]
    assert len(parent_texts) == 1
    progress = [e for e in events if e["type"] == "sub_agent_progress"]
    assert any(e.get("text") == "sub result" for e in progress)


# ------------------------------------- budget nudge honesty/pruning (#190)


@pytest.mark.asyncio
async def test_final_budget_turn_message_is_honest_about_grace(fake_model, tmp_path):
    """#190: the last budgeted turn must never be called "final" — a grace
    wrap-up turn follows when it ends on tool calls. The message must say
    the budget ends after this turn, and must not claim this is the last
    chance to act."""
    defn = AgentDef(name="t", description="", body="b", max_turns=2)
    for _ in range(2):
        fake_model.append([
            {"type": "tool_calls", "tool_calls": [{
                "id": "c", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]},
            {"type": "finish", "reason": "tool_calls"},
        ])
    # Grace turn ends on tool calls too.
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    result = await subagents.run_sub_agent(defn, "loop", str(tmp_path))
    assert result["status"] == "max_turns"
    assert result["turns"] == 3  # 2 budgeted + 1 grace
    # Nudges ride the user role now: strict templates reject a system
    # message after the first ("System message must be at the beginning").
    all_notes = [
        m["content"]
        for messages in fake_model.messages for m in messages
        if m["role"] == "user" and m.get("content")
        and ("budget" in m["content"].lower() or "converge" in m["content"].lower()
             or "wrap-up" in m["content"].lower())
    ]
    final_note = all_notes[-1]  # grace-turn note is appended last
    assert "final budgeted turn" not in final_note
    # It must not claim THIS turn is the last chance to act...
    assert "this is the final" not in final_note.lower()
    # ...while still saying the budget ends after this turn...
    assert "budget" in final_note.lower()
    # ...and it still asks for a final answer.
    assert "final answer" in final_note.lower()


@pytest.mark.asyncio
async def test_convergence_nudges_collapse_to_one(fake_model, tmp_path):
    """#190: closing turns carry at most ONE convergence nudge — each new
    nudge replaces the previous one instead of accumulating."""
    defn = AgentDef(name="t", description="", body="b", max_turns=6)
    for i in range(6):
        fake_model.append([
            {"type": "tool_calls", "tool_calls": [{
                "id": f"c{i}", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]},
            {"type": "finish", "reason": "tool_calls"},
        ])
    # Grace turn produces the final answer.
    fake_model.append([
        {"type": "content", "text": "done"},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(defn, "loop", str(tmp_path))
    assert result["status"] == "max_turns"

    # Per-call snapshots are real copies now, so each call can be asserted
    # against the state it actually saw.
    def nudges(messages):
        # The #190 convergence nudge only (the grace call's separate
        # "Turn budget exhausted." note is asserted below) — now on the
        # user role: strict templates reject a late system message.
        return [
            m["content"] for m in messages
            if m["role"] == "user"
            and ("converging now" in m["content"] or "wrap-up" in m["content"])
        ]

    snapshots = fake_model.messages
    assert len(snapshots) == 7  # 6 budgeted turns + 1 grace call
    # First nudge lands on turn 4 for max_turns=6: the condition is
    # remaining < max(3, max_turns // 5), so turns 4/5/6 are closing turns
    # and turn 3 (3 remaining) gets nothing.
    assert nudges(snapshots[0]) == []
    assert nudges(snapshots[1]) == []
    assert nudges(snapshots[2]) == []
    assert len(nudges(snapshots[3])) == 1
    # Across every call, at most ONE nudge is present (collapse, not
    # accumulate) — meaningful only because the snapshots are copies.
    for messages in snapshots:
        assert len(nudges(messages)) <= 1, nudges(messages)
    # The last budgeted turn's nudge is the honest wrap-up wording.
    assert "wrap-up" in nudges(snapshots[5])[0]
    # The grace call keeps the wrap-up nudge PLUS the for-else's
    # "Turn budget exhausted." note appended on top.
    grace_msgs = snapshots[6]
    assert any(
        "Turn budget exhausted" in m["content"]
        for m in grace_msgs if m["role"] == "user"
    )
    assert "wrap-up" in nudges(grace_msgs)[0]


# ------------------------------------------------- turn budget (issue #15B)


@pytest.mark.asyncio
async def test_budget_warning_note_near_end(fake_model, tmp_path):
    """A system note tells the model to converge near the budget's end."""
    defn = AgentDef(name="t", description="", body="b", max_turns=3)
    for _ in range(3):
        fake_model.append([
            {"type": "tool_calls", "tool_calls": [{
                "id": "c", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]},
            {"type": "finish", "reason": "tool_calls"},
        ])
    fake_model.append([
        {"type": "content", "text": "converged"},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(defn, "loop", str(tmp_path))
    assert result["status"] == "max_turns"
    assert result["output"] == "converged"
    messages_arg = fake_model.messages
    # The grace turn's budget note is the last message fed to the model —
    # user role now (strict templates reject a late system message).
    assert messages_arg[-1][-1]["role"] == "user"
    assert "budget" in messages_arg[-1][-1]["content"].lower()


@pytest.mark.asyncio
async def test_grace_turn_executes_tool_and_stops(fake_model, tmp_path):
    """Grace turn: exactly one extra model call; its tool call runs; the
    run stops regardless; the note says output was produced."""
    defn = AgentDef(name="t", description="", body="b", max_turns=1)
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c2", "type": "function",
            "function": {"name": "write_file", "arguments": json.dumps({
                "path": "out.txt", "content": "deliverable",
            })},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    result = await subagents.run_sub_agent(defn, "write it", str(tmp_path))
    assert result["status"] == "max_turns"
    assert result["turns"] == 2  # budget turn + exactly one grace turn
    assert result["note"] == (
        "hit turn budget; grace turn ended on tool calls without a final answer"
    )
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "deliverable"
    roles = [e["role"] for e in result["transcript"]]
    assert roles == ["user", "assistant", "tool", "assistant", "tool"]


@pytest.mark.asyncio
async def test_grace_turn_enforces_allowlist(fake_model, tmp_path):
    """#188 return trip: the grace-turn loop enforces the tool allowlist
    like the normal loop — a disallowed tool call gets the structured
    error result and never executes."""
    defn = AgentDef(name="t", description="", body="b", tools=["read_file"],
                    max_turns=1)
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c2", "type": "function",
            "function": {"name": "write_file", "arguments": json.dumps({
                "path": "out.txt", "content": "should never land",
            })},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    result = await subagents.run_sub_agent(defn, "write it", str(tmp_path))
    assert result["status"] == "max_turns"
    assert result["turns"] == 2
    # The write was blocked: no file, structured error in the transcript.
    assert not (tmp_path / "out.txt").exists()
    tool_entry = result["transcript"][4]
    assert "allowed tool set" in json.loads(tool_entry["content"])["error"]


@pytest.mark.asyncio
async def test_grace_turn_text_becomes_output(fake_model, tmp_path):
    """Grace turn ends with text: that text is the output, status max_turns."""
    defn = AgentDef(name="t", description="", body="b", max_turns=1)
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "here is the final answer"},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(defn, "wrap up", str(tmp_path))
    assert result["status"] == "max_turns"
    assert result["turns"] == 2
    assert result["output"] == "here is the final answer"
    assert result["note"] == (
        "hit turn budget; produced output in a final wrap-up turn"
    )


@pytest.mark.asyncio
async def test_grace_turn_empty_output_note(fake_model, tmp_path):
    """Grace turn produces nothing: the note says so, output falls back."""
    defn = AgentDef(name="t", description="", body="b", max_turns=1)
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([{"type": "finish"}])
    result = await subagents.run_sub_agent(defn, "nothing", str(tmp_path))
    assert result["status"] == "max_turns"
    assert result["turns"] == 2
    assert result["output"] == (
        "[sub-agent hit its turn budget without a final answer]"
    )
    assert result["note"] == "hit turn budget without a final answer"


@pytest.mark.asyncio
async def test_no_warning_note_early_in_budget(fake_model, tmp_path):
    """No convergence note while plenty of budget remains."""
    defn = AgentDef(name="t", description="", body="b", max_turns=10)
    fake_model.append([
        {"type": "content", "text": "quick answer"},
        {"type": "finish"},
    ])
    result = await subagents.run_sub_agent(defn, "quick", str(tmp_path))
    assert result["status"] == "completed"
    assert "note" not in result
    messages_arg = fake_model.messages
    assert all(
        not (m["role"] == "system" and "turns remain" in m.get("content", ""))
        for messages in messages_arg
        for m in messages
    )


