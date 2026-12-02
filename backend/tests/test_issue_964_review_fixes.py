"""Issue #964 review round: own-code fixes (host_mcp lifecycle + config
validation + the host-connection prompt slot).

Findings verified live on the #964 squash and fixed here:

- start_sync leaked the ready child when _write_state failed (untracked
  server stop_sync can never find);
- stop_sync cleared _SESSION without confirming the child exited (a
  failed taskkill made every later stop a silent no-op);
- prompt_section stopped a child mid-startup (start_sync holds _LOCK for
  the whole readiness wait; _alive() is False until it registers);
- ensure_started left _START_KICKED set after a successful start, so the
  NEXT cold start (child died / switch toggled) was a permanent
  "starting in background" no-op;
- PUT {"mcp":{"host":true}} persisted a non-object host value, which
  made host_mcp._cfg() raise AttributeError on every later turn;
- the host connection (port + bearer key) rode the FROZEN system-prompt
  head: a restart replayed a stale key and a first turn that raced the
  background start froze without the section at all. It now rides a
  per-turn tail message (the #844 objective-tail class) and the head no
  longer carries it.
"""

import asyncio
import json
from unittest import mock

import pytest

from backend.agent import config, host_mcp


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("YAAH_CONFIG_PATH", str(tmp_path / "config.json"))
    saved = dict(vars(config))
    import importlib

    importlib.reload(config)
    yield config
    monkeypatch.delenv("YAAH_CONFIG_PATH")
    for key, value in saved.items():
        setattr(config, key, value)


class _FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self._alive = True

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self._alive = False

    def wait(self, timeout=None):
        self._alive = False
        return 0


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch, tmp_path):
    monkeypatch.setattr(host_mcp, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(host_mcp, "_SESSION", None)
    monkeypatch.setattr(host_mcp, "_START_KICKED", False)
    yield


def _wire_start_deps(monkeypatch, tmp_path, *, probe_up=True):
    (tmp_path / "vendor" / "windows_mcp").mkdir(parents=True, exist_ok=True)
    py = tmp_path / "python" / "python.exe"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"fake")
    monkeypatch.setattr(host_mcp, "_toolkit_python", lambda: py)
    monkeypatch.setattr(
        host_mcp, "_vendor_dir", lambda: tmp_path / "vendor" / "windows_mcp"
    )
    monkeypatch.setattr(host_mcp, "_probe", lambda port: probe_up)


# ---------------------------------------------------------------- start/stop


def test_start_kills_child_when_state_write_fails(cfg, monkeypatch, tmp_path):
    """A ready child whose connection info cannot be published must be
    terminated and reaped before the retry: leaving it alive leaks an
    untracked server that stop_sync can never find."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    _wire_start_deps(monkeypatch, tmp_path)

    procs = []

    def fake_popen(cmd, **kwargs):
        if "windows_mcp" in cmd:
            p = _FakeProc()  # stays alive: the probe answers
            procs.append(p)
            return p
        return _FakeProc()

    monkeypatch.setattr(host_mcp.subprocess, "Popen", fake_popen)

    def boom(port, key):
        raise OSError("disk full")

    monkeypatch.setattr(host_mcp, "_write_state", boom)
    r = host_mcp.start_sync()
    assert r["running"] is False
    assert "state file" in r["error"]
    # Every started child was terminated, including the ready one.
    assert procs and all(not p._alive for p in procs)
    assert host_mcp._SESSION is None


def test_stop_keeps_session_when_child_survives(cfg, monkeypatch, tmp_path):
    """taskkill's exit status is not the child's: a stop whose kill did
    not land must keep ownership so it can be retried, not report
    stopped=True while the server keeps running."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)

    class StubbornProc(_FakeProc):
        def terminate(self):
            pass  # the kill silently fails to land

        def wait(self, timeout=None):
            # The child SURVIVES the kill attempt (old code never calls
            # wait at all; new code calls it and must notice this).
            time.sleep(0.02)
            return None

    proc = StubbornProc()
    host_mcp._SESSION = {"proc": proc, "pid": proc.pid, "port": 12345}
    host_mcp.state_file().write_text(
        json.dumps({"port": 12345, "key": "k"}), encoding="utf-8"
    )
    r = host_mcp.stop_sync()
    assert r["stopped"] is False
    assert host_mcp._SESSION is not None  # ownership kept for a retry

    # A later stop with the child now dead drops ownership cleanly
    # (the server is gone; "stopped" refers to a kill that landed).
    proc._alive = False
    r2 = host_mcp.stop_sync()
    assert host_mcp._SESSION is None
    assert "no host MCP server running" in r2["note"]


# ---------------------------------------------------------------- startup race


def test_prompt_section_never_stops_a_starting_child(cfg, monkeypatch, tmp_path):
    """With the gate ON and the child not yet registered (a background
    start holds _LOCK for the whole readiness wait), prompt_section must
    return quietly and NOT stop the child the start is about to
    publish."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})

    stop_calls = []

    def guarded_stop():
        stop_calls.append(1)
        return {"stopped": False}

    monkeypatch.setattr(host_mcp, "stop_sync", guarded_stop)
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    # A live child is mid-registration (not yet visible to _alive()).
    session = {"proc": _FakeProc(), "pid": 7, "port": 9999}
    monkeypatch.setattr(host_mcp, "_SESSION", session)

    assert host_mcp.prompt_section() == ""
    assert stop_calls == []  # the starting child was left alone
    assert host_mcp._SESSION is session


def test_prompt_section_stops_child_when_gate_turned_off(cfg, monkeypatch, tmp_path):
    """The pre-existing contract stays: gate off + child alive means the
    section is withheld AND the child is stopped."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})
    proc = _FakeProc()
    host_mcp._SESSION = {"proc": proc, "pid": 42, "port": 12345}
    host_mcp.state_file().write_text(
        json.dumps({"port": 12345, "key": "sek"}), encoding="utf-8"
    )
    # Stub taskkill (a Windows binary absent from the Linux CI runners);
    # the kill must still be attempted against THIS child.
    with mock.patch.object(
        host_mcp.subprocess, "run", return_value=mock.Mock(returncode=0)
    ) as run:
        assert host_mcp.prompt_section() == ""
        assert host_mcp._SESSION is None
        assert any(
            str(proc.pid) in map(str, c.args[0]) for c in run.call_args_list
        ), "taskkill never targeted the live child"


# ---------------------------------------------------------------- kick flag


def test_ensure_started_resets_kick_flag_after_success(
    cfg, monkeypatch, tmp_path
):
    """After a successful background start the kick flag must clear, so a
    LATER cold start (child died, switch toggled off and on) is kicked
    instead of answering "starting in background" forever."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)

    import threading as _t

    started_ev = _t.Event()
    release = _t.Event()

    def slow_start_sync():
        with host_mcp._LOCK:
            started_ev.set()
            release.wait(timeout=5)
        return {"running": True}  # the start SUCCEEDS

    monkeypatch.setattr(host_mcp, "start_sync", slow_start_sync)

    first = host_mcp.ensure_started()
    assert first["running"] is False
    assert started_ev.wait(timeout=5)
    # While in flight the flag is set (dedup window).
    assert host_mcp._START_KICKED is True
    release.set()
    # Wait for the kick thread to finish its success path.
    import time as _time

    for _ in range(100):
        if host_mcp._START_KICKED is False:
            break
        _time.sleep(0.05)
    assert host_mcp._START_KICKED is False, (
        "flag stayed set after a successful start: the next cold start "
        "would be a permanent no-op"
    )


# ---------------------------------------------------------------- host tail


def test_host_tail_message_carries_current_connection(cfg, monkeypatch):
    """The per-turn tail carries the CURRENT endpoint only while the gate
    is on and the child is alive; otherwise it is absent."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    assert host_mcp.host_connection_tail_message() is None  # gate off

    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    assert host_mcp.host_connection_tail_message() is None  # not running

    monkeypatch.setattr(host_mcp, "_alive", lambda: True)
    host_mcp._SESSION = {"proc": _FakeProc(), "pid": 5, "port": 7777}
    host_mcp.state_file().write_text(
        json.dumps({"port": 7777, "key": "kkk"}), encoding="utf-8"
    )
    tail = host_mcp.host_connection_tail_message()
    assert tail is not None
    assert tail["role"] == "user"  # strict template: one system row only
    body = tail["content"]
    assert "http://127.0.0.1:7777/mcp" in body
    assert "Bearer kkk" in body
    assert "host-mcp-connection" in body


def test_frozen_head_no_longer_carries_the_host_section(cfg, monkeypatch):
    """The head is frozen for the conversation's life but the endpoint
    changes per start: the head must not embed it (stale key after a
    backend restart; a first turn that raced the start froze without it
    forever)."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    monkeypatch.setattr(host_mcp, "_alive", lambda: True)
    host_mcp._SESSION = {"proc": _FakeProc(), "pid": 5, "port": 7777}
    host_mcp.state_file().write_text(
        json.dumps({"port": 7777, "key": "kkk"}), encoding="utf-8"
    )
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})
    from backend.agent.loop import _default_system_prompt

    prompt = _default_system_prompt("")
    assert "Host desktop control" not in prompt
    assert "Bearer kkk" not in prompt


# ---------------------------------------------------------------- settings API


def _client_with_temp_config(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    monkeypatch.setattr(mainmod, "save_config", cfgmod.save_config)
    from backend.main import app

    return TestClient(app), cfgmod


def test_settings_api_rejects_non_object_mcp_host(tmp_path, monkeypatch):
    """PUT {"mcp":{"host":true}} used to persist host=true, which made
    host_mcp._cfg() raise AttributeError during prompt construction on
    every later turn. It must 422 without saving; a real host object
    still saves."""
    client, cfgmod = _client_with_temp_config(monkeypatch, tmp_path)
    with client as c:
        for bad in (True, False, "x", 1, [True]):
            r = c.put("/api/config", json={"mcp": {"host": bad}})
            assert r.status_code == 422, (bad, r.status_code)
        saved = cfgmod.load_config()
        assert not isinstance(saved.get("mcp", {}).get("host"), bool)
        # A valid host-only patch still works and merges over the default.
        r = c.put("/api/config", json={"mcp": {"host": {"enabled": True}}})
        assert r.status_code == 200
        assert cfgmod.load_config()["mcp"]["host"]["enabled"] is True
