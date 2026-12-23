"""Isolate tests from the user's real data.

Must run before any backend import: redirects the database and config
to throwaway files so pytest never creates conversations in (or reads
the provider config from) backend/data/.
"""
import json
import gc
import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="yaah-test-")
os.environ["YAAH_DB_PATH"] = os.path.join(_TMP, "agent.db")
os.environ["YAAH_CONFIG_PATH"] = os.path.join(_TMP, "config.json")
os.environ["YAAH_SKILLS_PATH"] = os.path.join(_TMP, "skills")
os.environ["YAAH_MEMORY_PATH"] = os.path.join(_TMP, "memory")
# Images too (#406): imagedata honors this override so pytest never
# touches the real backend/data/images either.
os.environ["YAAH_IMAGES_DIR"] = os.path.join(_TMP, "images")
# Skip mDNS LAN advertising: every TestClient(app) runs the app lifespan,
# and Zeroconf registration costs ~10s per boot (verified by profiling).
# No test exercises advertising; YAAH_NO_HOSTING is the supported switch.
os.environ["YAAH_NO_HOSTING"] = "1"


@pytest.fixture(autouse=True)
def _reset_shared_http_client():
    """#1087: model_client's pooled client is a process-lifetime
    singleton. Many test files patch httpx.AsyncClient on some module's
    namespace to pin a MockTransport; without a reset, whichever test
    builds the singleton first under ITS patch would serve every later
    test's model calls through the wrong transport (or a leaked one).
    Drop the singleton around every test in the suite."""
    from backend.agent import model_client as _mc

    _mc.reset_shared_client()
    yield
    _mc.reset_shared_client()


@pytest.fixture
def _reset_saved_devices():
    """Save and clear remote_devices config for isolated remote device tests."""
    from backend.agent import config as cfgmod
    saved = cfgmod.load_config()
    saved_devices = saved.get("remote_devices", [])
    cfgmod.save_config({"remote_devices": []})
    yield
    cfgmod.save_config({"remote_devices": saved_devices})


@pytest.fixture(autouse=True)
def _restore_global_config():
    """Config is the one GLOBAL the suite shares through the redirected
    YAAH_CONFIG_PATH file - and many test files write it wholesale
    (providers/active_provider/access_mode) without restoring it, which
    leaks into later tests that read ambient config: the rc.30 release
    gate failed on main._resolve_turn_scope qualifying a bare model with
    a leaked active_provider ("m" -> "local::m"), and the manifest
    harness (_prep_flags) leaks access_mode=plan into remote-runner's
    full-mode dispatch test (mutating tool blocked). The local
    per-file fixtures proved the polluters (test_prompt_manifest's
    harness, test_issue_428's wholesale writes, test_issue_430's
    config_only) - this session-wide restore makes every file safe and
    keeps the local ones as documentation."""
    from backend.agent import config as cfgmod

    snapshot = cfgmod.CONFIG_PATH.read_text(encoding="utf-8")
    yield
    cfgmod.CONFIG_PATH.write_text(snapshot, encoding="utf-8")


# The #1101 access-mode hold keeps module-level state in backend.agent.loop
# (_pending_mode_changes opened by a settings save or an exit_plan approval,
# _in_flight_tools registered per tool call). A test that opens a pending
# record and never settles it (no frontend polls in the suite) leaks it into
# every later test in the same worker: a later gate reading a DIFFERENT mode
# holds for the 5 s backstop and its 2 s approval budget expires - the
# shard-1 red this fixture fixes (test_exit_plan_approval's approve path
# opens a 'full' record; test_non_batch_calls_carry_duration_ms then reads
# 'ask' and self-deadlocks). Reset both registries around EVERY test, the
# same per-test isolation the config-restore fixture promises.
@pytest.fixture(autouse=True)
def _reset_access_mode_state():
    from backend.agent import loop as _loop

    # #1310: the pending-question hydration registry has the same leak
    # shape. test_access_modes' exit-plan unit parks a real registration
    # (kind "plan", call_id "c2") and never clears it; under the release
    # gate's xdist run the shared suite DB handed that conversation
    # numeric id 8, and the 1182 hub isolation test - which asserts the
    # registry is empty after its own teardown - read the foreign
    # (None, 8) record as its own leak. Snapshot/restore the whole gate
    # state around EVERY test: a test that parks without settling can
    # never poison a sibling, whatever conversation id it happened to
    # mint.
    _loop._pending_mode_changes.clear()
    _loop._in_flight_tools.clear()
    snap_args = dict(_loop._pending_question_args)
    snap_answers = dict(_loop._pending_answers)
    snap_owners = dict(_loop._pending_answer_owners)
    snap_remote = set(_loop._remote_pending_answers)
    yield
    _loop._pending_mode_changes.clear()
    _loop._in_flight_tools.clear()
    _loop._pending_question_args.clear()
    _loop._pending_question_args.update(snap_args)
    _loop._pending_answers.clear()
    _loop._pending_answers.update(snap_answers)
    _loop._pending_answer_owners.clear()
    _loop._pending_answer_owners.update(snap_owners)
    _loop._remote_pending_answers.clear()
    _loop._remote_pending_answers.update(snap_remote)


@pytest.fixture(autouse=True)
def _gc_after_test():
    yield
    # Force any leaked asyncio transport to fire __del__ right here, while
    # the loop that spawned it is freshly closed: attribution lands on the
    # test that leaked it instead of a random later test whose loop simply
    # happened to be current when GC fired (#82). Pairs with the
    # PytestUnraisableExceptionWarning -> error escalation in pytest.ini.
    gc.collect()


@pytest.fixture(autouse=True)
async def _join_extraction_tasks():
    """The turn-completion hook (#341) fires memory extraction as a
    DETACHED task; a test that drives a real turn with memory enabled
    ends with that task still pending. pytest-asyncio then closes the
    loop out from under it: the task dies mid-DB-call, its aiosqlite
    connection never closes (holding the shared suite DB's lock - later
    tests fail with 'database is locked') and the connection's
    non-daemon worker thread blocks interpreter exit (pytest 'finishes'
    then hangs for hours). Await or cancel the stragglers HERE, while
    the test's loop is still alive - one sweep covers every turn-driving
    test instead of each harness patching itself."""
    yield
    import asyncio

    from backend.agent import extract as _extract
    from backend.agent import loop as _loop

    pending = [
        t for t in (*_loop._extract_tasks, *_extract._tasks) if not t.done()
    ]
    for task in pending:
        # The scheduler swallows its own exceptions; awaiting is safe.
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            task.cancel()
    _loop._extract_tasks.clear()
    _extract._reset_state()

@pytest.fixture(autouse=True)
async def _join_server_runs():
    """#1203: the turn POST returns immediately and a server-task driver
    owns the run. A test that POSTs and asserts without waiting leaves the
    driver task running when pytest-asyncio closes the loop: the task dies
    mid-run ('Event loop is closed' unraisable, escalated to an error by
    pytest.ini) and can poison a sibling test whose loop simply happened to
    be current. Drain the registry HERE, while the test's loop is still
    alive - the same per-test isolation _join_extraction_tasks promises for
    the extraction tasks. Pending drivers get a short window to complete
    (stubbed models finish in milliseconds); stragglers are cancelled and
    awaited so their finallys release the claim."""
    yield
    import asyncio

    from backend.agent import loop as _loop

    tasks = [
        entry["task"] for entry in list(_loop._server_runs.values())
        if not entry["task"].done()
    ]
    # #1229 review round 16 (CodeRabbit minor, conftest.py:158): the
    # registry is NOT cleared before the waits - a teardown that
    # started before a driver armed its tape made run_agent's
    # identity check skip attaching the buffer, and a driver failing
    # during the grace period found no entry and published its error
    # without recording it on tape. Each entry retires its own task;
    # what is LEFT after the waits below is swept.
    for task in tasks:
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            task.cancel()
            # #1229 review (Minor): a driver that completes in response
            # to cancel() makes the SECOND wait raise CancelledError -
            # an Exception does not catch it, and an uncaught raise here
            # would abort the drain and skip every LATER driver. Wait
            # for completion and inspect the child's outcome separately;
            # the FIXTURE's own cancellation still propagates (a
            # CancelledError landing on THIS await is not swallowed -
            # only the shielded child's outcome is).
            done, _pending = await asyncio.wait({task}, timeout=2)
            if not done:
                continue
            try:
                task.result()
            except (asyncio.CancelledError, Exception):
                pass


# The suite's loop tests exercise tool MECHANICS (bash, file writes) with no
# user present to answer approval prompts; under the product default ("ask")
# the access-mode gate would block them forever. Run the suite with the gate
# wide open; the gate itself is covered in test_access_modes.py, which
# brings its own config per test.
with open(os.environ["YAAH_CONFIG_PATH"], "w", encoding="utf-8") as f:
    json.dump({"access_mode": "full"}, f)
