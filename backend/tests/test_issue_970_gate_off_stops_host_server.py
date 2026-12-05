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
host_connection_tail_message()) — kicked on a background thread so the
turn path never waits out stop_sync's taskkill (up to ~15 s) or exit
check (up to ~10 s more) — the CodeRabbit finding on the first cut,
which called stop_sync() inline and broke ensure_started's documented
"never blocks a turn" contract. The stop still lands by the next turn:
stop_sync keeps ownership on a failed kill, so the next gate-off call
kicks a retry, and _LOCK serializes overlapping kicks from consecutive
turns. These tests pin the contract at THAT call site:

- gate off + registered child alive -> stop kicked without blocking the
  turn, child stopped, ownership dropped;
- gate off + child mid-registration (a start kicked before the flip
  holds _LOCK) -> left alone this turn, no stop thread spawned;
- a slow kill still lands while the turn proceeds (the latency bound);
- consecutive gate-off calls while a stop is in flight stay prompt and
  end with exactly one outcome: child dead, ownership dropped;
- the tail message stays silent after the stop (no endpoint advertised
  for a server the gate turned off).
"""

import json
import threading
import time
from unittest import mock

import pytest

from backend.agent import config, host_mcp

STOP_THREAD_NAME = "yaah-host-mcp-stop"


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


def _wait_stop_kicks(timeout=5.0):
    """Join any gate-off stop threads this test kicked, so the
    assertions below see the stop's final state (the stop is
    asynchronous by design; the tests that care about the outcome
    wait it out, the tests that care about latency do not)."""
    for t in threading.enumerate():
        if t.name == STOP_THREAD_NAME and t is not threading.current_thread():
            t.join(timeout=timeout)


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch, tmp_path):
    monkeypatch.setattr(host_mcp, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(host_mcp, "_SESSION", None)
    monkeypatch.setattr(host_mcp, "_START_KICKED", False)
    yield
    # Keep tests hermetic: a lingering stop thread (e.g. after a failed
    # assertion) must not mutate _SESSION under a later test's
    # monkeypatched state. Runs while the patches above are still armed.
    _wait_stop_kicks(timeout=5.0)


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
    ensure_started() call stops the child and drops ownership (the stop
    is kicked in the background; the test waits out the kick)."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    proc = _register_live_child(port=12345)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})

    with _stub_taskkill() as run:
        r = host_mcp.ensure_started()
        assert r["running"] is False
        _wait_stop_kicks()
        assert host_mcp._SESSION is None, (
            "ownership kept after a landed stop"
        )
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
        _wait_stop_kicks()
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
        _wait_stop_kicks()
    s = host_mcp.status_sync()
    assert s["enabled"] is False
    assert s["running"] is False


def test_ensure_started_leaves_starting_child_alone_when_gate_off(
    cfg, monkeypatch
):
    """A child mid-registration (a start kicked before the flip holds
    _LOCK; _alive() is False until it publishes) is left alone this turn:
    no stop is kicked, ownership stays so the next turn's gate-off call
    finds it."""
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
    assert not any(
        t.name == STOP_THREAD_NAME for t in threading.enumerate()
    ), "a stop was kicked for a child that was not registered-alive"


def test_gate_off_stop_survives_a_stop_failure(cfg, monkeypatch):
    """If the kill attempt raises, the kick thread swallows it and the
    turn never sees the error; ownership is kept so a later turn (or the
    status stop button) can retry."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    _register_live_child(port=12348)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})

    with mock.patch.object(
        host_mcp.subprocess, "run", side_effect=OSError("taskkill vanished")
    ):
        r = host_mcp.ensure_started()  # must not raise
        assert r["running"] is False
        _wait_stop_kicks()  # the background kill attempt must have run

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
        _wait_stop_kicks()

    assert r["running"] is True
    assert proc._alive
    assert run.call_args_list == [], "a live server was stopped while enabled"


def test_gate_off_stop_returns_promptly_and_still_lands(cfg, monkeypatch):
    """The CodeRabbit finding on the first cut: stop_sync can wait ~15 s
    on taskkill + ~10 s on the exit check, and the turn path must not
    wait any of it. A SLOW kill still lands — in the background — while
    ensure_started returns at once."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    proc = _register_live_child(port=12350)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})
    kill_started = threading.Event()

    def slow_kill(cmd, **kwargs):
        kill_started.set()
        time.sleep(2.0)  # far under the real worst case, plenty for CI
        return mock.Mock(returncode=0)

    with mock.patch.object(host_mcp.subprocess, "run", side_effect=slow_kill):
        t0 = time.monotonic()
        r = host_mcp.ensure_started()
        elapsed = time.monotonic() - t0

        assert r["running"] is False
        assert elapsed < 1.0, (
            "the gate-off path waited on the kill instead of kicking it"
        )
        assert kill_started.wait(timeout=5), "the stop kick never ran"
        # The turn is long done here; the kill finishes on its own.
        _wait_stop_kicks()
        assert host_mcp._SESSION is None
        assert not proc._alive, "the slow kill never landed"


def test_consecutive_gate_off_turns_stay_prompt_and_converge(
    cfg, monkeypatch
):
    """Turn N kicks a stop that is still in flight when turn N+1 arrives
    (kill kept ownership because the child was mid-exit): the second
    call must also return at once, not pile a wait on _LOCK, and the
    end state must converge — child dead, ownership dropped."""
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    proc = _register_live_child(port=12351)
    cfg.save_config({"mcp": {"enabled": False, "host": {"enabled": True}}})
    first_kill_entered = threading.Event()
    release_first = threading.Event()

    def staged_kill(cmd, **kwargs):
        first_kill_entered.set()
        # The child exits mid-kill: turn 2 sees it dead either way, but
        # hold the lock window to overlap the two turns explicitly.
        release_first.wait(timeout=5)
        return mock.Mock(returncode=0)

    with mock.patch.object(
        host_mcp.subprocess, "run", side_effect=staged_kill
    ):
        t0 = time.monotonic()
        r1 = host_mcp.ensure_started()
        elapsed1 = time.monotonic() - t0
        assert elapsed1 < 1.0, "the first gate-off call blocked on the kill"
        assert first_kill_entered.wait(timeout=5)

        # Second turn while the first stop is still in flight: must not
        # block on _LOCK either.
        t1 = time.monotonic()
        r2 = host_mcp.ensure_started()
        elapsed2 = time.monotonic() - t1
        assert elapsed2 < 1.0, (
            "the second gate-off call waited out the in-flight stop"
        )
        assert r1["running"] is False and r2["running"] is False

        release_first.set()
        _wait_stop_kicks()

    assert host_mcp._SESSION is None
    assert not proc._alive, "the child outlived both stop kicks"


# ---------------------------------------------- #1019: re-enable during a stop window


def test_reenable_during_stop_window_does_not_report_running(
    cfg, monkeypatch, tmp_path
):
    """#1019: a gate-off stop kick ignores the kick-flag protocol, and
    the gate-on path trusts _alive() on the DYING child - so a re-enable
    that lands mid-stop answered {"running": True} without starting or
    stopping anything (the prompt tail advertised a dead endpoint). The
    stop kick now claims _STOP_KICKED, and the gate-on path refuses to
    report running while a stop is in flight."""
    import time as _time

    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": True}}})
    proc = _register_live_child()

    # A stop_sync that holds _LOCK (as the real one does through
    # taskkill + the exit check) and keeps the child alive until
    # released - the stop window.
    release = threading.Event()
    entered = threading.Event()

    def slow_stop():
        with host_mcp._LOCK:
            entered.set()
            release.wait(timeout=5)
            proc._alive = False
            host_mcp._SESSION = None
            return {"stopped": True}

    monkeypatch.setattr(host_mcp, "stop_sync", slow_stop)

    # Turn N: gate OFF -> the background stop kick.
    cfg.save_config({"mcp": {"host": {"enabled": False}}})
    r = host_mcp.ensure_started()
    assert r["running"] is False
    assert entered.wait(timeout=5), "the stop kick never started"

    # The user re-enables before the stop lands.
    cfg.save_config({"mcp": {"host": {"enabled": True}}})

    # Turn N+1: the child is still _alive() (dying), but the stop is in
    # flight - the answer must NOT be running: True.
    r = host_mcp.ensure_started()
    assert r["running"] is False, r
    assert "stop" in r.get("note", ""), r

    release.set()
    _wait_stop_kicks(timeout=5.0)
    # After the stop lands and the gate is on, the next turn kicks the
    # start (the flag protocol is symmetric again).
    started = threading.Event()

    def fake_start():
        started.set()
        return {"running": True}

    monkeypatch.setattr(host_mcp, "start_sync", fake_start)
    r = host_mcp.ensure_started()
    assert started.wait(timeout=5), "no start was kicked after the stop landed"


def test_stop_kick_flag_clears_even_when_stop_raises(cfg, monkeypatch, tmp_path):
    """#1019: the durable risk - a stop thread that dies mid-flight must
    not leave the flag set, or every later gate-on turn answers
    'stopping' forever and nothing ever starts."""
    import time as _time

    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"host": {"enabled": False}}})
    _register_live_child()

    def boom():
        raise OSError("taskkill exploded")

    monkeypatch.setattr(host_mcp, "stop_sync", boom)
    r = host_mcp.ensure_started()
    assert r["running"] is False
    _wait_stop_kicks(timeout=5.0)
    assert host_mcp._STOP_KICKED is False, (
        "the stop flag stayed set after a failed stop: the gate-on path "
        "would wedge"
    )
