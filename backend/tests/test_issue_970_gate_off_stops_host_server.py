"""Issue #970: disabling host-side windows-mcp control did not stop the
running server.

PR #964 moved the host section out of the frozen system-prompt head into
the per-turn tail message (loop.py's host block), leaving prompt_section()
with zero production callers. Its side effect — stop_sync() when the gate
is off and the child is alive — went with it: flipping mcp.host.enabled
(or the mcp.enabled umbrella) off in Settings only wrote config, and the
desktop-control child kept serving until the backend restarted, with
status_sync reporting the contradiction {"enabled": false, "running": true}
while the Settings card promised "a host-control server stops on the
agent's next turn".

The fix wires the stop-on-gate-off into ensure_started() — the per-turn
call the loop actually makes (loop.py: ensure_started() then
host_connection_tail_message()). These tests pin the contract at THAT
call site, mirroring the contracts prompt_section's tests already pin:

- gate off + registered child alive -> child stopped, ownership dropped;
- gate off + child mid-registration (a start kicked before the flip
  holds _LOCK) -> left alone this turn (stop_sync would block the turn
  on _LOCK for the whole readiness wait and kill a child whose
  registration is about to publish), stopped on the next turn;
- the tail message stays silent after the stop (no endpoint advertised
  for a server the gate turned off).
"""

import json
import time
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


def _register_live_child(port=12345):
    proc = _FakeProc()
    host_mcp._SESSION = {"proc": proc, "pid": proc.pid, "port": port}
    host_mcp.state_file().write_text(
        json.dumps({"port": port, "key": "sek"}), encoding="utf-8"
    )
    return proc


def _stub_taskkill():
    """Stub taskkill (a Windows binary absent from the Linux CI runners)
    and return the mock so tests can assert the kill targeted THE child."""
    return mock.patch.object(
        host_mcp.subprocess, "run", return_value=mock.Mock(returncode=0)
    )


def test_ensure_started_stops_child_when_master_gate_off(
    cfg, monkeypatch
):
    """mcp.enabled=false + a still-running child: the per-turn
    ensure_started() call stops the child and drops ownership."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    proc = _register_live_child(port=12345)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})

    with _stub_taskkill() as run:
        r = host_mcp.ensure_started()

    assert r["running"] is False
    assert host_mcp._SESSION is None, "ownership kept after a landed stop"
    assert not proc._alive, "the live child was never killed"
    assert any(
        str(proc.pid) in map(str, c.args[0]) for c in run.call_args_list
    ), "taskkill never targeted the live child"
    # The endpoint the dead server published must not be advertised.
    assert host_mcp.host_connection_tail_message() is None


def test_ensure_started_stops_child_when_host_flag_off(cfg, monkeypatch):
    """mcp.enabled stays on but the host sub-flag flips off: the same
    stop contract — host_control_enabled() is the umbrella AND the
    sub-flag, so this path is what the Settings card's host toggle hits."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    proc = _register_live_child(port=12346)
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": False}}})

    with _stub_taskkill() as run:
        r = host_mcp.ensure_started()

    assert r["running"] is False
    assert host_mcp._SESSION is None
    assert not proc._alive
    assert any(
        str(proc.pid) in map(str, c.args[0]) for c in run.call_args_list
    ), "taskkill never targeted the live child"


def test_ensure_started_status_reports_stopped(cfg, monkeypatch):
    """After the gate-off stop, status_sync must not report the
    {"enabled": false, "running": true} contradiction from the issue."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    _register_live_child(port=12347)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})

    with _stub_taskkill():
        host_mcp.ensure_started()
    s = host_mcp.status_sync()
    assert s["enabled"] is False
    assert s["running"] is False


def test_ensure_started_leaves_starting_child_alone_when_gate_off(
    cfg, monkeypatch
):
    """A child mid-registration (a start kicked before the flip holds
    _LOCK; _alive() is False until it publishes) is left alone this turn:
    stop_sync would block the turn on _LOCK for the whole readiness wait
    and kill a child whose registration is about to succeed (#964
    contract, now mirrored here). Ownership stays so the next turn's
    gate-off stop finds it."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})

    stop_calls = []

    def guarded_stop():
        stop_calls.append(1)
        return {"stopped": False}

    monkeypatch.setattr(host_mcp, "stop_sync", guarded_stop)
    monkeypatch.setattr(host_mcp, "_alive", lambda: False)
    session = {"proc": _FakeProc(), "pid": 7, "port": 9999}
    host_mcp._SESSION = session

    r = host_mcp.ensure_started()

    assert r["running"] is False
    assert stop_calls == [], "a starting child was stopped mid-registration"
    assert host_mcp._SESSION is session


def test_gate_off_stop_survives_a_stop_failure(cfg, monkeypatch):
    """If the kill attempt raises, ensure_started still reports running
    False and never raises into the turn loop — ownership is kept so a
    later turn (or the status stop button) can retry."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    _register_live_child(port=12348)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})

    with mock.patch.object(
        host_mcp.subprocess, "run", side_effect=OSError("taskkill vanished")
    ):
        r = host_mcp.ensure_started()  # must not raise

    assert r["running"] is False
    assert host_mcp._SESSION is not None, (
        "a failed kill must keep ownership so the stop can be retried"
    )


def test_gate_on_does_not_stop_a_live_child(cfg, monkeypatch):
    """Guard against over-reach: with the gate ON, ensure_started must
    not stop anything (the happy path keeps the server up)."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    proc = _register_live_child(port=12349)
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})

    with _stub_taskkill() as run:
        r = host_mcp.ensure_started()

    assert r["running"] is True
    assert proc._alive
    assert run.call_args_list == [], "a live server was stopped while enabled"


def test_stop_never_blocks_the_turn_on_a_start_in_flight(cfg, monkeypatch):
    """The gate-off stop must stay prompt even while a background start
    holds _LOCK: a turn-critical path must not wait out the readiness
    wait. (The stop targets only a REGISTERED child, which start_sync
    publishes under _LOCK — so in practice this stop runs only when no
    start is mid-flight; pinned here as a latency bound.)"""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})
    proc = _register_live_child(port=12350)

    def slow_kill(cmd, **kwargs):
        time.sleep(0.3)  # a slow taskkill, well under the old readiness wait
        return mock.Mock(returncode=0)

    with mock.patch.object(host_mcp.subprocess, "run", side_effect=slow_kill):
        t0 = time.monotonic()
        r = host_mcp.ensure_started()
        elapsed = time.monotonic() - t0

    assert r["running"] is False
    assert host_mcp._SESSION is None
    assert elapsed < 5.0, "the gate-off stop blocked the turn path"
