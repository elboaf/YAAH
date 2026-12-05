"""Host-side windows-mcp control (#959, supersedes ADR-0013).

The agent can drive the HOST desktop (screenshot, list windows, mouse,
keyboard, app control) through the SAME vendored windows-mcp server it
drives in the sandbox — but this time running on the host, as a child
process of the backend.

Design (see docs/adr/0027-host-windows-mcp-control.md):

- The server is a SEPARATE process on the toolkit's Python (the frozen
  backend.exe does not carry fastmcp), so the backend's import graph
  stays free of comtypes/fastmcp (the #339 tripwire keeps passing: no
  hook machinery in backend source, no host desktop tools in the
  registry — the host surface is an MCP endpoint the loop points the
  model at, exactly like the sandbox's mcp.json).
- Bound to 127.0.0.1 ONLY, on a random free port, behind a random
  bearer key persisted at ~/.yaah/mcp-host.json (connection info
  surfaced to the model through the prompt section, the same way the
  sandbox surfaces mcp.json).
- ``control.enabled = false`` is passed on every start: 0.9.0's control
  coordinator installs low-level physical-input hooks at boot when
  control is enabled, and a resident hook-hosting process is exactly
  what caused #299's cursor hitches (ADR-0013's reason for being).
  The takeover overlay/consent machinery is out of scope; the user's
  safety net is the chat stop button.
- Off by DEFAULT (mcp.host.enabled=false): the power switch from #961
  (mcp.enabled) is the umbrella; this sub-flag keeps the host surface
  opt-in. A flag flip takes effect at the next start (the next turn,
  or an app restart) — same lifecycle semantics as the sandbox.
"""

import json
import logging
import os
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from backend.agent import config as config_mod

log = logging.getLogger(__name__)

# Path helpers, NOT module-level Path constants: Path.home() is resolved
# lazily so the module imports cleanly in environments without a home
# dir (the CI Linux runners), and tests redirect per test.
MAX_START_ATTEMPTS = 2


def _base_dir() -> Path:
    # HOME-less environments (the CI Linux runners): fall back to a
    # temp-backed root so the module stays importable and startable —
    # host control is a no-op there anyway (Windows-only).
    try:
        return Path.home() / ".yaah"
    except RuntimeError:
        return Path(os.environ.get("TEMPDIR", tempfile.gettempdir())) / "yaah-host-mcp"


def state_file() -> Path:
    return _base_dir() / "mcp-host.json"


def log_dir() -> Path:
    return _base_dir() / "logs"

_SESSION: dict | None = None
_LOCK = threading.Lock()
# Guards only the kick flag, never held during a cold start: the turn
# loop's ensure_started must return immediately while a start runs on a
# background thread (start_sync holds _LOCK for the whole start).
_KICK_LOCK = threading.Lock()
_START_KICKED = False


def _cfg() -> dict:
    raw = config_mod.load_config().get("mcp") or {}
    return {
        "enabled": bool((raw or {}).get("enabled", True)),
        "host": {
            "enabled": bool(((raw or {}).get("host") or {}).get("enabled", False)),
        },
    }


def _is_windows() -> bool:
    """The platform check, isolated so tests can patch THIS (not the
    global os.name — mutating os.name flips pathlib.Path to Windows
    flavor process-wide, which breaks Path resolution on Linux runners)."""
    return os.name == "nt"


def host_control_enabled() -> bool:
    """The full gate: the #961 umbrella switch AND the host sub-flag."""
    return _is_windows() and _cfg()["enabled"] and _cfg()["host"]["enabled"]


def _free_port() -> int:
    """A port the OS reports as free at this instant (races are tolerated:
    a bind failure surfaces as a start error the model can see)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _toolkit_python() -> Path | None:
    """The toolkit's Python, by the same candidate order as the sandbox
    launcher (the host server needs the vendored deps, which the
    toolkit's site-packages already carry after any sandbox use)."""
    from backend.agent import sandbox as sb

    tk = sb.toolkit_dir()
    for name in ("python314", "python313", "python312", "python"):
        p = tk / name / "python.exe"
        if p.exists():
            return p
    return None


def _vendor_dir() -> Path | None:
    from backend.agent import sandbox as sb

    tk = sb.toolkit_dir()
    vendor = tk / "vendor" / "windows_mcp"
    return vendor if vendor.exists() else None


def _state() -> dict:
    f = state_file()
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(port: int, key: str) -> None:
    state_file().parent.mkdir(parents=True, exist_ok=True)
    state_file().write_text(json.dumps(
        {"port": port, "key": key}), encoding="utf-8")


def _alive() -> bool:
    if not _SESSION or _SESSION.get("proc") is None:
        return False
    return _SESSION["proc"].poll() is None


def start_sync() -> dict:
    """Start (or reuse) the host windows-mcp server. Idempotent: a live
    server is returned as-is. Best-effort logging; a failure never
    blocks a turn — the model simply gets no host section next turn."""
    if not host_control_enabled():
        return {"running": False,
                "note": "host control is disabled (Settings > Windows-MCP)"}
    with _LOCK:
        if _alive():
            try:
                s = _state()
            except Exception:  # noqa: BLE001
                s = {}
            return {"running": True, "url": _url(s), "key": s.get("key", "")}

        # Environment lookups (toolkit dir, vendor tree) live in other
        # modules and may hit Path.home(); a failure there is an
        # environment error, reported — never raised. A turn must not
        # die because host control can't resolve its paths. Resolve and
        # check EACH dependency independently so a missing Python
        # short-circuits before the vendor lookup is even attempted
        # (and vice versa).
        try:
            py = _toolkit_python()
        except Exception as e:  # noqa: BLE001
            log.warning("host mcp python lookup failed: %s", e)
            return {"running": False,
                    "error": f"cannot resolve the toolkit Python: {e}"}
        if py is None:
            return {"running": False,
                    "error": "no toolkit Python found for the host "
                             "windows-mcp server"}
        try:
            vendor = _vendor_dir()
        except Exception as e:  # noqa: BLE001
            log.warning("host mcp vendor lookup failed: %s", e)
            return {"running": False,
                    "error": f"cannot resolve the vendored windows_mcp: {e}"}
        if vendor is None:
            return {"running": False,
                    "error": "no vendored windows_mcp in the toolkit "
                             "(seed it with a sandbox boot or app start)"}

        last_err = ""
        for _ in range(MAX_START_ATTEMPTS):
            port = _free_port()
            key = uuid.uuid4().hex
            logs = log_dir()
            logs.mkdir(parents=True, exist_ok=True)
            out = open(logs / "mcp-host.out.log", "ab")
            err = open(logs / "mcp-host.err.log", "ab")
            env = dict(os.environ)
            # PYTHONPATH is the VENDOR ROOT (the dir containing the
            # package) and cwd is NOT the package dir: a package-dir cwd
            # makes '' resolve to the package itself and shadows it —
            # `python -m windows_mcp` then dies with 'No module named
            # windows_mcp' (verified live, 2026-12-01).
            env["PYTHONPATH"] = str(vendor.parent)
            env["WINDOWS_MCP_AUTH_KEY"] = key
            cmd = [str(py), "-m", "windows_mcp", "serve",
                   "--transport", "streamable-http",
                   "--host", "127.0.0.1", "--port", str(port),
                   "--auth-key", key,
                   # No LL input hooks at boot (ADR-0013's #299 lesson):
                   # the control coordinator stays off; the takeover
                   # overlay and consent flow are out of scope.
                   "--config", str(_host_config_file())]
            try:
                proc = subprocess.Popen(
                    cmd, stdout=out, stderr=err, env=env,
                    cwd=str(vendor.parent),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as e:
                out.close()
                err.close()
                return {"running": False, "error": str(e)}
            # Ready = the port answers (401 without the key is up).
            up = False
            for _ in range(30):
                time.sleep(1)
                if proc.poll() is not None:
                    break
                up = _probe(port)
                if up:
                    break
            if not up:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True, timeout=10,
                    )
                except Exception:
                    proc.terminate()
                try:
                    # The tree-kill above is best-effort (#964 review): reap
                    # whatever survived so a retry can't orphan a running
                    # server nobody holds a handle to.
                    proc.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    pass
                last_err = _tail_error()
                continue
            try:
                _write_state(port, key)
            except Exception as e:  # noqa: BLE001
                # The child is RUNNING but its connection info could not be
                # published: this attempt failed. Terminate and reap before
                # the retry — leaving it alive would leak an untracked
                # server that stop_sync() can never find (#964 review).
                log.warning("host mcp state write failed: %s", e)
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True, timeout=10,
                    )
                except Exception:
                    proc.terminate()
                try:
                    proc.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    pass
                last_err = f"could not write the state file: {e}"
                continue
            global _SESSION
            _SESSION = {"proc": proc, "pid": proc.pid, "port": port}
            log.info("host windows-mcp up on 127.0.0.1:%d", port)
            return {"running": True, "url": _url({"port": port}),
                    "key": key}
        return {"running": False,
                "error": f"host windows-mcp failed to start: {last_err}"}


def _host_config_file() -> Path:
    """A per-install windows-mcp config with control disabled (the
    takeover/consent overlay and its LL hooks stay off — see the module
    docstring). Written next to the state file, never user-facing.

    Issue #973: the write is ATOMIC (tmp + os.replace) and the file is
    VALIDATED on every call, not just created once. A truncated/partial
    write leaves a file that still parses as TOML but is missing the
    ``enabled`` key — and the vendored loader's default for that key is
    ``True``, which would boot the server with the physical-input hooks
    the whole file exists to keep off. A file that does not carry the
    required content verbatim is rewritten; if the file still cannot be
    vouched for afterwards, the start fails loudly (a nonexistent
    --config path) instead of booting with an unverified file."""
    f = _base_dir() / "mcp-host.toml"
    required = "[control]\nenabled = false\npolicy = \"relaxed\"\n"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        current = None
        if f.exists():
            try:
                current = f.read_text(encoding="utf-8")
            except OSError:
                current = None
        if current != required:
            # Atomic write: tmp file + os.replace, so a torn write can
            # never leave a half-written config behind.
            tmp = f.with_name(f.name + f".tmp{os.getpid()}")
            tmp.write_text(required, encoding="utf-8")
            os.replace(tmp, f)
        # Verify AFTER the write: the file must carry the exact content.
        # Anything else means the safety guarantee is broken — fail the
        # start loudly (nonexistent path) instead of handing the server
        # an unverified, potentially control-enabled file.
        try:
            if f.read_text(encoding="utf-8") != required:
                log.warning(
                    "host_mcp: %s failed verification; refusing to start "
                    "with an unverified config (#973)", f,
                )
                return _UNSAFE_CONFIG
        except OSError:
            log.warning("host_mcp: %s unreadable; refusing to start", f)
            return _UNSAFE_CONFIG
    except OSError as e:
        # Cannot write or verify: never hand the server a file we cannot
        # vouch for.
        log.warning("host_mcp: config write failed (%s); refusing to start", e)
        return _UNSAFE_CONFIG
    return f


# Sentinel returned by _host_config_file when the config cannot be made
# safe (#973): a path that cannot exist, so the vendored loader raises
# FileNotFoundError and the start fails loudly instead of booting with a
# truncated/partial file whose missing keys default to control ENABLED.
_UNSAFE_CONFIG = Path(__file__).parent / "__mcp_host_config_unsafe__.toml"


def _probe(port: int) -> bool:
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=1)
        s.close()
        return True
    except OSError:
        return False


def _tail_error() -> str:
    f = log_dir() / "mcp-host.err.log"
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "no error output"
    return text.strip()[-400:] or "no error output"


def _url(s: dict) -> str:
    port = (s or {}).get("port") or 0
    return f"http://127.0.0.1:{port}/mcp"


def status_sync() -> dict:
    s = _state()
    running = _alive() and bool(s.get("port"))
    return {
        "enabled": host_control_enabled(),
        "running": running,
        **({"url": _url(s), "key": s.get("key", "")} if running else {}),
        "note": (
            "the host windows-mcp server drives this machine's real "
            "desktop: screenshot, window list, mouse, keyboard, app "
            "control. Loopback + bearer auth only; the connection "
            "info is in the prompt section while running."
        ),
    }


def stop_sync() -> dict:
    global _SESSION
    with _LOCK:
        if not _alive():
            _SESSION = None
            return {"stopped": False, "note": "no host MCP server running"}
        proc = _SESSION.get("proc")
        try:
            if _is_windows() and proc is not None:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True, timeout=15,
                )
            elif proc is not None:
                proc.terminate()
        except Exception as e:  # noqa: BLE001
            return {"stopped": False, "note": f"stop attempt failed: {e}"}
        # Confirm the child actually exited before dropping ownership
        # (#964 review): taskkill reports its own status, not the child's.
        # A failed kill with the session cleared made every later stop a
        # silent no-op while the server kept running.
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass
        if proc.poll() is None:
            return {
                "stopped": False,
                "note": "the host windows-mcp server did not exit; "
                        "ownership kept so stop can be retried",
            }
        _SESSION = None
        return {"stopped": True, "note": "host windows-mcp server stopped"}


def prompt_section() -> str:
    """Host-control guidance, appended to the system prompt only while
    the server is running (or starts on the first turn). Mirrors the
    sandbox's prompt_section shape (H1 opener, --- separator added by
    the caller). Never raises: prompt build is a turn-critical path and
    must survive environments where the home dir (and therefore the
    state file) is unreadable — the section is simply absent."""
    try:
        s = _state()
    except Exception:  # noqa: BLE001
        return ""
    if not host_control_enabled() or (_alive() and not s.get("port")):
        # The gate is off (Settings cleared mcp.host.enabled or the
        # #961 master switch), or the child runs without published
        # connection info (useless). Stop the already-running child so
        # the model can no longer drive the desktop next turn.
        stop_sync()
        return ""
    if not _alive():
        # Startup is incomplete (a background kick holds _LOCK for the
        # whole readiness wait) or the child exited. Never stop_sync()
        # here: it would block this prompt build on _LOCK for the full
        # startup wait and then terminate the child start_sync just
        # registered (#964 review). ensure_started()'s kick flag owns
        # retrying; there is nothing to clean up.
        return ""
    return (
        "# Host desktop control (windows-mcp, host-side)\n\n"
        "- You can drive THIS machine's real desktop through the "
        "windows-mcp MCP server over HTTP: "
        f"{_url(s)} with header `Authorization: Bearer "
        f"{s.get('key', '')}`. Same MCP flow as the sandbox server: "
        "POST initialize -> grab the mcp-session-id response header -> "
        "POST notifications/initialized -> tools/list and tools/call "
        "with the mcp-session-id header on every request. NO trailing "
        "slash on /mcp (it 307-redirects and drops the body).\n"
        "- Tool set: Screenshot, Snapshot (UIA tree with labeled "
        "elements — call it first and use its labels/locs), Click, "
        "Type, Move, Scroll, Shortcut, Clipboard, App, Process, "
        "DisplayInventory, Notification.\n"
        "- This touches the USER'S REAL DESKTOP. Prefer the sandbox VM "
        "for anything disposable or exploratory; use the host only "
        "when the work genuinely must happen on this machine, and "
        "release/stop when done (a host MCP stop is available to the "
        "harness, not to you).\n"
        "- The user's physical input always takes priority: if the "
        "user grabs the mouse or keyboard mid-task, stop and wait.\n"
    )


def ensure_started() -> dict:
    """Best-effort start used by the turn loop: NON-blocking. A live
    server is reported as-is; a cold start is kicked on a background
    thread (boot can take a few seconds — the first turn renders without
    the host section, the next carries the connection info). With the
    gate off, a still-running child is kicked to stop on a background
    thread too (#970) — also non-blocking. Never raises, never blocks a
    turn."""
    global _START_KICKED
    if not host_control_enabled():
        # Gate off (#970): a child left running from before the flip is
        # stopped HERE. The loop's other host call (the tail message)
        # goes silent without stopping anything, and the old
        # stop-on-gate-off lived in prompt_section(), which the #964
        # prompt-slot move left with no production caller — so the
        # disable never reached the running server. This is the
        # Settings card's "stops on the agent's next turn" promise.
        # The stop runs on a background thread: stop_sync can wait ~15 s
        # on taskkill and ~10 s more on the exit check, and this is a
        # turn-critical path — "never blocks a turn" must hold even
        # here (CodeRabbit review of the first cut, which called
        # stop_sync inline). Only a REGISTERED child is stopped: one
        # mid-registration (a start kicked before the flip holds _LOCK)
        # is left alone — its registration is about to publish; the
        # next turn's gate-off call stops it. A stop that fails keeps
        # ownership, so the next turn kicks a retry; _LOCK serializes
        # overlapping kicks from consecutive turns, and a kick that
        # finds the child already dead just drops ownership.
        if _alive():

            def _stop_kick():
                try:
                    stop_sync()
                except Exception as e:  # noqa: BLE001 — never dies here
                    log.warning("host mcp stop-on-gate-off failed: %s", e)

            threading.Thread(
                target=_stop_kick, name="yaah-host-mcp-stop", daemon=True
            ).start()
            return {"running": False,
                    "note": "host control disabled: stopping the still-"
                            "running server in the background"}
        return {"running": False}
    try:
        if _alive():
            return {"running": True}
        with _KICK_LOCK:
            if _alive():
                return {"running": True}
            if not _START_KICKED:
                _START_KICKED = True

                def _kick():
                    global _START_KICKED
                    try:
                        r = start_sync()
                        # Reset the flag no matter which way the attempt
                        # ends (#964 review): leaving it set after a
                        # SUCCESS stranded the next cold start (child
                        # died / user toggled the switch off and back on)
                        # as a permanent "starting in background" no-op.
                        # _alive() still prevents duplicate live servers.
                        with _KICK_LOCK:
                            _START_KICKED = False
                        if not r.get("running"):
                            log.info(
                                "host mcp background start reported: %s",
                                r.get("error") or r.get("note"),
                            )
                    except Exception as e:  # noqa: BLE001
                        with _KICK_LOCK:
                            _START_KICKED = False
                        log.warning("host mcp start failed: %s", e)

                t = threading.Thread(
                    target=_kick, name="yaah-host-mcp-start", daemon=True)
                t.start()
                return {"running": False, "note": "starting in background"}
            # A start is already in flight (kicked by a prior call):
            # report it without blocking on _LOCK.
            return {"running": False, "note": "starting in background"}
    except Exception as e:  # noqa: BLE001 — a turn must never die here
        log.warning("host mcp start failed: %s", e)
        return {"running": False, "error": str(e)}


def host_connection_tail_message() -> dict | None:
    """The host server's CURRENT connection info as a tail message.

    The frozen system-prompt head must stay byte-stable (#375), but the
    host connection (port + bearer key) changes with every server start
    and the server may not even be up when the head freezes — a head-baked
    endpoint goes stale on the first backend restart (#964 review). This
    rides the per-turn tail slot instead (the same class as the #844
    objective tail and the todo tail): fresh every turn, prefix cache
    untouched. Role: user — the strict chat template rejects a second
    system message.
    """
    if not host_control_enabled() or not _alive():
        return None
    try:
        s = _state()
    except Exception:  # noqa: BLE001
        return None
    if not s.get("port"):
        return None
    return {
        "role": "user",
        "content": (
            "<host-mcp-connection>\n"
            "# Host desktop control (windows-mcp, host-side) — current\n"
            "connection info (refreshed every turn):\n"
            "- Drive THIS machine's real desktop through the windows-mcp\n"
            "  MCP server over HTTP: "
            f"{_url(s)} with header `Authorization: Bearer "
            f"{s.get('key', '')}`.\n"
            "- Same MCP flow as the sandbox server: POST initialize ->\n"
            "  grab the mcp-session-id response header -> POST\n"
            "  notifications/initialized -> tools/list and tools/call\n"
            "  with the mcp-session-id header on every request. NO\n"
            "  trailing slash on /mcp (it 307-redirects and drops the\n"
            "  body).\n"
            "- Tool set: Screenshot, Snapshot (UIA tree with labeled\n"
            "  elements — call it first and use its labels/locs), Click,\n"
            "  Type, Move, Scroll, Shortcut, Clipboard, App, Process,\n"
            "  DisplayInventory, Notification.\n"
            "- This touches the USER'S REAL DESKTOP. Prefer the sandbox\n"
            "  VM for anything disposable or exploratory; use the host\n"
            "  only when the work genuinely must happen on this machine,\n"
            "  and release/stop when done (a host MCP stop is available\n"
            "  to the harness, not to you).\n"
            "- The user's physical input always takes priority: if the\n"
            "  user grabs the mouse or keyboard mid-task, stop and wait.\n"
            "</host-mcp-connection>"
        ),
    }
