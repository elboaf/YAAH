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
import threading
from pathlib import Path

stop_event = threading.Event()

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


def test_host_config_file_heals_truncated_write(cfg, monkeypatch, tmp_path):
    """Issue #973: a truncated/partial mcp-host.toml still parses as
    valid TOML but is missing ``enabled`` - and the vendored loader's
    default for that key is True, which would boot the server with the
    physical-input hooks the file exists to keep off. The helper must
    REWRITE any file that does not carry the required content verbatim,
    on every call (not just when missing)."""
    import tomllib

    f = tmp_path / "mcp-host.toml"

    # First call writes the full, correct file.
    out = host_mcp._host_config_file()
    assert out == f
    data = tomllib.loads(f.read_text(encoding="utf-8"))
    assert data["control"]["enabled"] is False

    # Simulate a torn write: valid TOML, key absent.
    f.write_text("[control]\n", encoding="utf-8")
    out = host_mcp._host_config_file()
    data = tomllib.loads(f.read_text(encoding="utf-8"))
    assert data["control"]["enabled"] is False, "truncated file not healed"

    # Simulate an empty file (write raised mid-way).
    f.write_text("", encoding="utf-8")
    out = host_mcp._host_config_file()
    data = tomllib.loads(f.read_text(encoding="utf-8"))
    assert data["control"]["enabled"] is False, "empty file not healed"

    # Wrong policy value: rewritten to the required content too.
    f.write_text("[control]\nenabled = false\npolicy = \"strict\"\n",
                 encoding="utf-8")
    host_mcp._host_config_file()
    assert "relaxed" in f.read_text(encoding="utf-8")


def test_host_config_file_write_is_atomic(cfg, monkeypatch, tmp_path):
    """Issue #973: the config write goes through a tmp file + replace,
    so a crash mid-write can never leave a half-written config on the
    path the server reads."""
    import backend.agent.host_mcp as hm

    replaces = []
    real_replace = hm.os.replace

    def spy_replace(src, dst):
        replaces.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(hm.os, "replace", spy_replace)
    f = tmp_path / "mcp-host.toml"
    f.write_text("[control]\n", encoding="utf-8")  # force the write path
    host_mcp._host_config_file()
    assert len(replaces) == 1
    src, dst = replaces[0]
    assert dst == str(f)
    assert src.startswith(str(f)) and src != str(f)  # a tmp sibling
    # The tmp sibling is gone after the replace.
    assert not (tmp_path / Path(src).name).exists()


# ------------------------------------------------------------------ ensure_started (non-blocking)


def test_ensure_started_nonblocking_while_start_runs(cfg, monkeypatch, tmp_path):
    """The second ensure_started must return immediately while a cold
    start holds _LOCK: the kick flag is guarded by a separate short-lived
    lock, so a running start never stalls a later turn's build."""
    import time

    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)

    started = threading.Event()

    def slow_start_sync():
        # Hold _LOCK to simulate the real start (start_sync owns it for
        # the whole cold start). Block until the test releases us.
        with host_mcp._LOCK:
            started.set()
            stop_event.wait(timeout=5)
        return {"running": True}

    monkeypatch.setattr(host_mcp, "start_sync", slow_start_sync)

    # First call kicks the background start and returns promptly.
    first = host_mcp.ensure_started()
    assert first["running"] is False
    assert started.wait(timeout=5)  # the kick actually entered start_sync

    # Second call must NOT block on _LOCK for the duration of the start.
    t0 = time.monotonic()
    second = host_mcp.ensure_started()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0  # returned promptly, never waited out the start
    assert second["running"] is False  # start still in flight
    stop_event.set()  # let the blocked start finish


# ------------------------------------------------------------------ prompt


def test_prompt_section_only_when_running(cfg, monkeypatch, tmp_path):
    # The gate must be on for the section to appear: both a dead server
    # and a disabled gate yield no section.
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    assert host_mcp.prompt_section() == ""

    # Disabled gate (master switch off) with a still-running server:
    # the section must NOT be advertised, and the stale child is stopped.
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})
    host_mcp._SESSION = {"proc": _FakeProc(), "pid": 42, "port": 12345}
    host_mcp.state_file().write_text(
        json.dumps({"port": 12345, "key": "sek"}), encoding="utf-8")
    assert host_mcp.prompt_section() == ""
    # The still-running child was stopped by the disabled gate.
    assert host_mcp._SESSION is None

    # Enabled + alive: the section appears with the connection info.
    # Reset _alive (the first sub-case monkeypatched it to False) so the
    # real _SESSION check reads as running again.
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_alive", lambda: True)
    host_mcp._SESSION = {"proc": _FakeProc(), "pid": 42, "port": 12345}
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
