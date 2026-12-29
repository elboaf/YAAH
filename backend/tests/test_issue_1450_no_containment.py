"""Issue #1450: the file tools have no workspace containment gate.

resolve_path resolves absolute paths as-is and relative paths against the
workspace root; reads and writes alike accept any path the process can
reach. These tests pin the new behavior end to end (tool executors, not
just the resolver).
"""
import pytest

from backend.agent.tools import execute_tool, resolve_path, workspace_root


def test_resolve_path_absolute_and_escaping(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "elsewhere" / "x.txt"

    # relative: against the workspace root
    assert resolve_path(str(ws), "a/b.txt") == (ws / "a" / "b.txt").resolve()
    # absolute: as-is, no containment check
    assert resolve_path(str(ws), str(outside)) == outside.resolve()
    # escaping: resolves, never raises
    assert resolve_path(str(ws), "../elsewhere/x.txt") == outside.resolve()


@pytest.mark.asyncio
async def test_read_and_write_outside_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    sibling = tmp_path / "sibling.txt"

    # write via an escaping relative path
    r = await execute_tool("write_file", {"path": "../sibling.txt", "content": "hello"}, str(ws))
    assert not r.get("error"), r
    assert sibling.read_text() == "hello"

    # read it back via an absolute path (read_file prefixes line numbers)
    r = await execute_tool("read_file", {"path": str(sibling)}, str(ws))
    assert "hello" in r.get("content", ""), r

    # write via an absolute path outside the workspace
    other = tmp_path / "other.txt"
    r = await execute_tool("write_file", {"path": str(other), "content": "abs"}, str(ws))
    assert not r.get("error"), r
    assert other.read_text() == "abs"

    # edit_file across the boundary
    r = await execute_tool(
        "edit_file", {"path": str(other), "old_text": "abs", "new_text": "edited"}, str(ws)
    )
    assert not r.get("error"), r
    assert other.read_text() == "edited"

    # move_file from inside to outside and back
    inside = ws / "in.txt"
    inside.write_text("m")
    moved = tmp_path / "moved.txt"
    r = await execute_tool("move_file", {"src": "in.txt", "dst": str(moved)}, str(ws))
    assert not r.get("error"), r
    assert moved.read_text() == "m" and not inside.exists()
    r = await execute_tool("move_file", {"src": str(moved), "dst": str(ws / "back.txt")}, str(ws))
    assert not r.get("error"), r
    assert (ws / "back.txt").read_text() == "m"

    # delete_file outside the workspace
    doomed = tmp_path / "doomed.txt"
    doomed.write_text("d")
    r = await execute_tool("delete_file", {"path": str(doomed)}, str(ws))
    assert not r.get("error"), r
    assert not doomed.exists()


def test_default_workspace_relative_base_unchanged():
    # The Default pseudo-workspace still resolves to home and stays the
    # base for relative paths (#1450 only removed the gate, not the base).
    from pathlib import Path

    assert workspace_root("") == Path.home().resolve()
    assert str(resolve_path("", "notes.txt")).startswith(str(Path.home().resolve()))
