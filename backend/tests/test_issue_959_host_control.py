"""Issue #959: host-side windows-mcp control (ADR 0027, supersedes 0013).

The agent may drive the host desktop through a backend-managed child
process running the vendored windows-mcp server. The invariants under
test:

- OFF by default, behind the #961 master switch AND the host sub-flag;
  non-Windows never runs it;
- the start command is loopback-only, bearer-authed, and passes
  `control.enabled = false` (no LL input hooks at rest — #299's
  machinery stays out);
- connection info is surfaced through the prompt section only while
  the server is running;
- the settings API validates mcp.host.enabled as a strict boolean and
  an umbrella-only save never wipes the host sub-block;
- the #339 tripwire still holds: no host desktop tools in the
  registry, no hook machinery in backend source (the vendored server
  is exempt — it runs as a child process, not inside the backend).
"""

import importlib
import json
import sys
from pathlib import Path

import pytest

from backend.agent import config, host_mcp


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("YAAH_CONFIG_PATH", str(tmp_path / "config.json"))
    saved = dict(vars(config))
    importlib.reload(config)
    yield config
    monkeypatch.delenv("YAAH_CONFIG_PATH")
    for key, value in saved.items():
        setattr(config, key, value)


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch, tmp_path):
    """Isolate the module's process registry + state file per test. The
    path helpers resolve lazily (no Path.home() at import time), so
    redirecting _base_dir is enough — and works on home-less CI runners."""
    monkeypatch.setattr(host_mcp, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(host_mcp, "_SESSION", None)
    monkeypatch.setattr(host_mcp, "_START_KICKED", False)
    yield


# ------------------------------------------------------------------ gates


def test_host_control_off_by_default(cfg):
    assert cfg.load_config()["mcp"]["host"]["enabled"] is False


def test_gate_requires_both_flags(cfg, monkeypatch):
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    assert host_mcp.host_control_enabled() is False  # host sub-flag off
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    assert host_mcp.host_control_enabled() is True
    # The #961 master switch also gates it.
    cfg.save_config({"mcp": {"enabled": False,
                             "host": {"enabled": True}}})
    assert host_mcp.host_control_enabled() is False


def test_gate_is_windows_only(cfg, monkeypatch):
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: False)
    assert host_mcp.host_control_enabled() is False


# ------------------------------------------------------------------ start


class _FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self._alive = True

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self._alive = False


def _wire_start_deps(monkeypatch, tmp_path, *, probe_up=True):
    (tmp_path / "vendor" / "windows_mcp").mkdir(parents=True)
    py = tmp_path / "python" / "python.exe"
    py.parent.mkdir(parents=True)
    py.write_bytes(b"fake")
    monkeypatch.setattr(host_mcp, "_toolkit_python", lambda: py)
    monkeypatch.setattr(host_mcp, "_vendor_dir",
                        lambda: tmp_path / "vendor" / "windows_mcp")
    monkeypatch.setattr(host_mcp, "_probe", lambda port: probe_up)
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr(host_mcp.subprocess, "Popen", fake_popen)
    return captured


def test_start_is_loopback_bearer_hookfree(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    captured = _wire_start_deps(monkeypatch, tmp_path)

    r = host_mcp.start_sync()
    assert r["running"] is True
    assert r["url"].startswith("http://127.0.0.1:")

    cmd = captured["cmd"]
    # Loopback bind, random port, bearer key passed both ways.
    assert "--host" in cmd and cmd[cmd.index("--host") + 1] == "127.0.0.1"
    port = int(cmd[cmd.index("--port") + 1])
    assert r["url"] == f"http://127.0.0.1:{port}/mcp"
    key = cmd[cmd.index("--auth-key") + 1]
    assert key == r["key"]
    # No LL hooks at rest: the generated config keeps control off. Read it
    # through the module's own path helper (a real in-test PosixPath) rather
    # than re-parsing the --config string into a Path.
    cfg_file = host_mcp._host_config_file()
    assert str(cfg_file) == cmd[cmd.index("--config") + 1]
    assert "enabled = false" in cfg_file.read_text(encoding="utf-8")
    # The connection info is persisted for the prompt section.
    state = json.loads(host_mcp.state_file().read_text(encoding="utf-8"))
    assert state == {"port": port, "key": key}


def test_start_refused_when_disabled(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    r = host_mcp.start_sync()
    assert r["running"] is False
    assert "disabled" in r["note"]


def test_start_reports_missing_dependencies(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_toolkit_python", lambda: None)
    r = host_mcp.start_sync()
    assert r["running"] is False
    assert "Python" in r["error"]


def test_start_retry_on_dead_process(cfg, monkeypatch, tmp_path):
    """A process that dies during readiness is reaped and retried; two
    consecutive failures surface the error, never a hung turn."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    (tmp_path / "vendor" / "windows_mcp").mkdir(parents=True)
    py = tmp_path / "python" / "python.exe"
    py.parent.mkdir(parents=True)
    py.write_bytes(b"fake")
    monkeypatch.setattr(host_mcp, "_toolkit_python", lambda: py)
    monkeypatch.setattr(host_mcp, "_vendor_dir",
                        lambda: tmp_path / "vendor" / "windows_mcp")
    monkeypatch.setattr(host_mcp, "_probe", lambda port: False)
    calls = {"n": 0}

    def fake_popen(cmd, **kwargs):
        # Count only the server starts; the taskkill reap inside the
        # failure path also flows through Popen (subprocess.run does).
        if "windows_mcp" in cmd:
            calls["n"] += 1
        p = _FakeProc()
        p._alive = False  # dies before the first probe
        return p

    monkeypatch.setattr(host_mcp.subprocess, "Popen", fake_popen)
    r = host_mcp.start_sync()
    assert r["running"] is False
    assert "failed to start" in r["error"]
    assert calls["n"] == host_mcp.MAX_START_ATTEMPTS


# ------------------------------------------------------------------ prompt


def test_prompt_section_only_when_running(monkeypatch, tmp_path):
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    assert host_mcp.prompt_section() == ""

    monkeypatch.setattr(host_mcp, "_alive", lambda: True)
    host_mcp.state_file().write_text(
        json.dumps({"port": 12345, "key": "sek"}), encoding="utf-8")
    text = host_mcp.prompt_section()
    assert "Host desktop control" in text
    assert "http://127.0.0.1:12345/mcp" in text
    assert "Bearer sek" in text
    assert "mcp-session-id" in text
    assert "trailing slash" in text.lower()


def test_stop_when_not_running(monkeypatch):
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    r = host_mcp.stop_sync()
    assert r["stopped"] is False


# ------------------------------------------------------------------ settings API


def test_api_host_enabled_strict_bool_and_merge(tmp_path, monkeypatch):
    """mcp.host.enabled must be a strict boolean (bool('false') is True),
    and an umbrella-only save must NOT wipe the host sub-block (the
    top-level merge replaces the mcp block wholesale)."""
    from fastapi.testclient import TestClient

    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    monkeypatch.setattr(mainmod, "save_config", cfgmod.save_config)
    from backend.main import app

    with TestClient(app) as client:
        # non-bool host.enabled is rejected
        r = client.put("/api/config",
                       json={"mcp": {"host": {"enabled": "false"}}})
        assert r.status_code == 422
        # enable host, then save the umbrella only: the host flag
        # survives the wholesale top-level merge
        r = client.put("/api/config",
                       json={"mcp": {"host": {"enabled": True}}})
        assert r.status_code == 200
        r = client.put("/api/config", json={"mcp": {"enabled": True}})
        assert r.status_code == 200
        got = client.get("/api/config").json()
        assert got["mcp"]["enabled"] is True
        assert got["mcp"]["host"]["enabled"] is True
        # and the host flag can still be flipped
        r = client.put("/api/config",
                       json={"mcp": {"host": {"enabled": False}}})
        assert r.status_code == 200
        got = client.get("/api/config").json()
        assert got["mcp"]["host"]["enabled"] is False


def test_api_mcp_host_status_route(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    monkeypatch.setattr(mainmod, "save_config", cfgmod.save_config)
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    # The status route calls ensure_started(): stub it so a Windows test
    # host never spawns a real server (or a background thread that
    # outlives this test and pollutes the popen counters of later tests).
    monkeypatch.setattr(host_mcp, "ensure_started",
                        lambda: {"running": False})
    from backend.main import app

    with TestClient(app) as client:
        r = client.get("/api/mcp-host/status")
        assert r.status_code == 200
        body = r.json()
        assert body["running"] is False
        # off by default (host sub-flag)
        assert body["enabled"] is False
        r = client.post("/api/mcp-host/stop")
        assert r.status_code == 200
        assert r.json()["stopped"] is False


# ------------------------------------------------------------------ tripwire


def test_registry_and_backend_stay_hookfree():
    """ADR 0027 keeps the #339 tripwire green BY CONSTRUCTION: the host
    surface is a child process, so the backend registry and source must
    still be free of host desktop tools and hook machinery."""
    from backend.agent import tools

    banned_names = {
        "screenshot", "list_windows", "read_ui_tree", "focus_window",
        "mouse_move", "mouse_click", "mouse_drag", "mouse_scroll",
        "type_text", "press_key",
    }
    schema_names = {s["function"]["name"] for s in tools.TOOLS_SCHEMA}
    assert not schema_names & banned_names
    assert not set(tools.EXECUTORS) & banned_names

    backend_dir = Path(__file__).resolve().parents[1]
    for path in backend_dir.rglob("*.py"):
        if "bundled_toolkit" in path.parts or "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for banned in ("SetWindowsHookExW", "WH_MOUSE_LL",
                       "WH_KEYBOARD_LL", "pynput"):
            assert banned not in text, (path.name, banned)
    assert importlib.util.find_spec("backend.agent.computer") is None
    for mod in ("pynput", "mss", "uiautomation"):
        assert mod not in sys.modules, mod
