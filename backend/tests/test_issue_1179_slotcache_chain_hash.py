"""Issue #1179: content-verify the conv bin at save AND load.

llama-server's slot save/restore API treats the filename as an opaque
string - the harness owns bin selection. The BASE identity already
hashes (api + model + stable-core prompt + tools) at every gate; the
CONV bin did not: its ledger entry carried only the prompt-head key, so
a bin whose covered prefix no longer exists in the replayed
conversation still restored. The live shape: a compaction fold rewrites
the replay to [summary + recent tail]; every check passed (head
unchanged, token size huge - never junk) and the restore re-prefilled
essentially everything past the system block.

The fix: flush() fingerprints the REPLAYED history the turn ran with
(chain_key + chain_len on the ledger entry); the gate re-fingerprints
the current replay and restores the conv bin only when the recorded
prefix still matches. Mismatch (a fold, any non-append rewrite) or a
missing chain (pre-#1179 save) is a cache miss - BASE fallback, never a
conv restore. Append-only growth (the normal case) still matches: the
exempt tail is the newest few messages, and the load side verifies the
recorded prefix however far the replay grew.

No network: every server touch is faked (same discipline as
test_slotcache.py / test_issue_1148_slotcache_targeting.py).
"""

import json

import pytest

from backend.agent import slotcache as sc

TOOLS = [{"type": "function", "function": {"name": "bash"}}]

API = "http://h:8080/v1"
PRESET = "x2.m"
SP = "S" * 2000


# ---------------------------------------------------------------------------
# Pure chain math
# ---------------------------------------------------------------------------


def _hist(n=8):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " * 20}
        for i in range(n)
    ]


def test_chain_key_stable_across_append_only_growth():
    """The steady state: the conversation grew by two messages. The key
    the flush recorded for turn N must still verify at turn N+1."""
    h = _hist(8)
    key, n = sc.chain_key_of(h)
    grown = h + [{"role": "user", "content": "next " * 30},
                 {"role": "assistant", "content": "resp " * 30}]
    entry = {"chain_key": key, "chain_len": n}
    assert sc.chain_matches(entry, grown) is True
    # The window stays pinned: the grown replay carries MORE fingerprints,
    # but only the recorded prefix length is hashed for the comparison.
    _, n2 = sc.chain_key_of(grown)
    assert n2 > n


def test_chain_key_breaks_on_any_pinned_prefix_edit():
    h = _hist(8)
    key, n = sc.chain_key_of(h)
    entry = {"chain_key": key, "chain_len": n}
    # A mid-conversation message changed (a row edit, a re-inline drift).
    tampered = [dict(h[0], content="EDITED " * 20)] + h[1:]
    assert sc.chain_matches(entry, tampered) is False
    # A message was INSERTED into the pinned window (a fold's summary).
    shifted = [{"role": "user", "content": "<compacted_history>x</compacted_history>"}] + h
    assert sc.chain_matches(entry, shifted) is False


def test_chain_key_breaks_on_compaction_fold():
    """THE #1179 shape: the fold drops rows <= watermark and injects the
    summary. The conv bin saved the full pre-fold prefix; the replayed
    prompt after the fold shares nothing past the system block."""
    h = _hist(8)
    key, n = sc.chain_key_of(h)
    entry = {"chain_key": key, "chain_len": n}
    folded = (
        [{"role": "user", "content": "<compacted_history>summary</compacted_history>"}]
        + h[-3:]
    )
    assert sc.chain_matches(entry, folded) is False
    # Even when the fold KEEPS enough rows to cover the recorded length,
    # the injected summary shifts every fingerprint - still a miss.
    folded_long = (
        [{"role": "user", "content": "<compacted_history>summary</compacted_history>"}]
        + h[3:]
    )
    assert len(sc.history_chain_digests(folded_long)) >= n
    assert sc.chain_matches(entry, folded_long) is False


def test_chain_key_exempt_tail_edits_do_not_break_the_match():
    """The slot checkpoint is a PREFIX: the newest CHAIN_TAIL_EXEMPT
    messages are the tail the server re-prefills anyway, so editing them
    between save and load must not disqualify the bin."""
    h = _hist(8)
    key, n = sc.chain_key_of(h)
    entry = {"chain_key": key, "chain_len": n}
    assert n == len(h) - sc.CHAIN_TAIL_EXEMPT
    tail_edit = h[:-1] + [{"role": "assistant", "content": "a different final answer"}]
    assert sc.chain_matches(entry, tail_edit) is True


def test_chain_unverifiable_entry_is_a_cache_miss():
    """A pre-#1179 entry (no chain fields) and a save that saw no
    keyable history both record nothing - the load side must treat them
    as unverifiable and fall back (returned as None; decide() maps it
    to the BASE)."""
    h = _hist(8)
    assert sc.chain_matches({"n_tokens": 5}, h) is None
    assert sc.chain_matches({}, h) is None
    assert sc.chain_matches({"chain_key": "abc"}, h) is None  # no length
    assert sc.chain_matches({"chain_key": "abc", "chain_len": 0}, h) is None
    assert sc.chain_matches({"chain_key": "abc", "chain_len": "x"}, h) is None
    # No history at all: the recorded prefix is trivially gone - a
    # definite miss (decide() maps it to the BASE exactly like None).
    key, n = sc.chain_key_of(h)
    assert sc.chain_matches({"chain_key": key, "chain_len": n}, None) is False


def test_chain_key_of_empty_and_tiny_histories():
    assert sc.chain_key_of(None) is None
    assert sc.chain_key_of([]) is None
    # All messages inside the exempt tail -> nothing to key.
    assert sc.chain_key_of(_hist(2)) is None
    assert sc.chain_key_of(_hist(sc.CHAIN_TAIL_EXEMPT)) is None
    # One message past the exemption -> a keyable chain of one.
    key, n = sc.chain_key_of(_hist(sc.CHAIN_TAIL_EXEMPT + 1))
    assert n == 1 and key


def test_msg_fingerprint_covers_role_ids_and_content_shape():
    """The fingerprint must move when anything the server prefills
    moves: role, tool_call ids, tool-call names AND ARGUMENTS, the full
    content (including edits in the middle of a long body), and parts
    shape."""
    base = {"role": "user", "content": "x" * 800}
    f = sc._msg_fingerprint
    assert f(base) == f(dict(base))
    assert f(base) != f(dict(base, role="assistant"))
    assert f(base) != f(dict(base, content="y" * 800))
    # An edit in the MIDDLE of a long body (the head and tail slices are
    # identical): full-content hashing catches it.
    mid_edit = "x" * 400 + "A" + "x" * 399
    assert f(base) != f(dict(base, content=mid_edit))
    # Tool metadata - including the ARGUMENTS (a remote snapshot can
    # retain the id and name while changing what it passed).
    tool = {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{\"cmd\": \"ls\"}"}}],
    }
    assert f(tool) != f(dict(
        tool,
        tool_calls=[{"id": "c1", "function": {"name": "bash", "arguments": "{\"cmd\": \"rm -rf /\"}"}}],
    ))
    assert f(tool) != f(dict(tool, tool_calls=[{"id": "c2", "function": {"name": "bash"}}]))
    assert f(tool) != f(dict(tool, tool_calls=[{"id": "c1", "function": {"name": "read"}}]))
    # A tool RESULT row's tool_call_id.
    res = {"role": "tool", "tool_call_id": "c1", "content": "ok"}
    assert f(res) != f(dict(res, tool_call_id="c9"))
    # Parts lists: text content and the image-part count are hashed.
    parts = [
        {"type": "text", "text": "look at this"},
        {"type": "image_url", "image_url": {"url": "file:///a.png"}},
    ]
    parts2 = [
        {"type": "text", "text": "look at this"},
        {"type": "image_url", "image_url": {"url": "file:///a.png"}},
        {"type": "image_url", "image_url": {"url": "file:///b.png"}},
    ]
    p1 = {"role": "user", "content": parts}
    p2 = {"role": "user", "content": parts2}
    p3 = {"role": "user", "content": [dict(parts[0], text="changed")] + parts[1:]}
    assert f(p1) != f(p2) != f(p3)
    # A non-dict message (corrupt replay row) does not crash the chain -
    # the row is DROPPED from the digest list, which conservatively
    # shifts the chain (a corrupt replay can never launder a match).
    assert sc.history_chain_digests([base, "junk", None]) == [f(base)]


def test_chain_matches_catches_middle_edit_in_long_tool_result():
    """A 200KB tool result edited in the middle (same head, same tail,
    similar length) must break the chain - the checkpoint's proof is
    only as strong as the weakest link. The message sits INSIDE the
    pinned window (not the exempt tail)."""
    h = _hist(8)
    big = {"role": "tool", "tool_call_id": "c1", "content": "log line\n" * 20000}
    h_with_big = h[:3] + [big] + h[3:]  # index 3: inside the pinned window
    key, n = sc.chain_key_of(h_with_big)
    assert n > 3  # the big message's fingerprint is part of the key
    entry = {"chain_key": key, "chain_len": n}
    assert sc.chain_matches(entry, h_with_big) is True
    tampered = list(h_with_big)
    tampered[3] = dict(big, content="log line\n" * 10000 + "ERROR DETAIL\n" + "log line\n" * 9999)
    # Same head, same tail, nearly the same length: only a middle edit.
    assert sc.chain_matches(entry, tampered) is False


# ---------------------------------------------------------------------------
# Integration: flush records the chain, the gate verifies it
# (fakes copied from test_slotcache.py's discipline - no network)
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


def _models_payload(preset=PRESET, args=None):
    return {
        "data": [
            {
                "id": preset,
                "status": {"value": "loaded", "args": args or ["--port", "1"]},
            }
        ]
    }


def _slot_payload(id_task=5, n_prompt=1000):
    return [{"id": 0, "is_processing": False, "id_task": id_task,
             "n_prompt_tokens": n_prompt}]


class _Router:
    """Minimal scriptable router: /v1/models, /slots, slot actions."""

    def __init__(self):
        self.models = _models_payload()
        self.slot = _slot_payload()
        self.posts: list[tuple[str, str]] = []
        self.n_saved = 5000  # size-distinct from the BASE's 90

    async def get(self, url, **kw):
        if "/v1/models" in url:
            return _FakeResp(200, self.models)
        if "/slots?" in url:
            return _FakeResp(200, self.slot)
        return _FakeResp(404)

    async def post(self, url, json=None, **kw):
        fname = (json or {}).get("filename", "")
        self.posts.append((url, fname))
        if "action=save" in url:
            target = int(url.split("/slots/")[1].split("?")[0])
            self.slot = [
                dict(s, n_prompt_tokens=self.n_saved)
                if s.get("id") == target else dict(s)
                for s in self.slot
            ]
        return _FakeResp(200, {"id_slot": 0, "n_saved": self.n_saved,
                               "n_written": 4096})

    def install(self, monkeypatch):
        async def _get(base, path, timeout, api_key=None):
            resp = await self.get(f"{base}{path}")
            if resp.status_code != 200:
                raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
            return resp.json()

        async def _post(base, id_slot, action, model, filename="", api_key=None):
            resp = await self.post(
                f"{base}/slots/{id_slot}?action={action}",
                json={"model": model, "filename": filename},
            )
            if resp.status_code != 200:
                raise sc._Degraded(f"HTTP {resp.status_code} for {action}")
            return resp.json()

        monkeypatch.setattr(sc, "_get_json", _get)
        monkeypatch.setattr(sc, "_post_action", _post)


@pytest.fixture
def clean_env(monkeypatch):
    sc.reset_state()
    yield
    sc.reset_state()


@pytest.fixture
def router_cfg(monkeypatch):
    cfg = {
        "api_base": API,
        "api_key": "",
        "model": PRESET,
        "reasoning_effort": "",
        "active_provider": "llamacpp",
        "providers": {
            "llamacpp": {"api_base": API, "api_key": "", "model": PRESET}
        },
    }
    monkeypatch.setattr("backend.agent.config.load_config", lambda: cfg)
    monkeypatch.setattr("backend.agent.model_client.load_config", lambda: cfg)


def _seed(tmp_path, base_name, conv_entry):
    # Round 10 (CodeRabbit #1447): the seeded BASE carries the verified
    # post-save receipt - the fallback-candidate rule now requires
    # ``attrib.verified``; these tests are about the CONV entry, not
    # the BASE's eligibility.
    sc._write_ledger(API, PRESET, {"bins": [
        {"file": base_name, "kind": "base", "n_tokens": 90, "n_written": 900,
         "boot": "bootA", "id_task_at_save": 6, "prompt_key": base_name,
         "attrib": {"id_task": 6, "n_tokens": 90, "verified": True,
                    "ts": 1},
         "ts": 1},
        conv_entry,
    ]})


@pytest.mark.asyncio
async def test_flush_records_chain_and_gate_restores_on_match(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """The #1179 happy path: flush fingerprints the replay it saved; the
    next gate verifies the SAME replay and restores the conv bin."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API, PRESET, SP, TOOLS)
    hist = _hist(8)
    sc._write_ledger(API, PRESET, {"bins": [
        {"file": base_name, "kind": "base", "n_tokens": 90, "n_written": 900,
         "boot": "bootA", "id_task_at_save": 6, "prompt_key": base_name,
         "attrib": {"id_task": 6, "n_tokens": 90, "verified": True,
                    "ts": 1},
         "ts": 1},
    ]})
    # The gate establishes ownership (BASE exists -> restore path, or hot).
    await sc.gate(
        model="", effort="", conversation_id=77,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist,
    )
    # Turn-end flush: the conv entry must carry the chain.
    await sc.flush(
        model="", effort="", conversation_id=77,
        system_prompt=SP, tools=TOOLS, history=hist,
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    conv = next(b for b in ledger["bins"] if b["file"] == "conv-77.bin")
    key, n = sc.chain_key_of(hist)
    assert conv["chain_key"] == key
    assert conv["chain_len"] == n

    # The next turn (cold - id_task moved): the chain verifies, the conv
    # bin restores.
    router.slot = _slot_payload(id_task=99)
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=77,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist,
    )
    restores = [f for u, f in router.posts if "action=restore" in u]
    assert restores and restores[0] == "conv-77.bin", router.posts


@pytest.mark.asyncio
async def test_flush_without_history_records_no_chain(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """A flush that saw no history (fresh-context mode) must NOT mint a
    keyless-but-present chain: no fields, so the next gate treats the
    entry as unverifiable and falls back to the BASE."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API, PRESET, SP, TOOLS)
    sc._write_ledger(API, PRESET, {"bins": [
        {"file": base_name, "kind": "base", "n_tokens": 90, "n_written": 900,
         "boot": "bootA", "id_task_at_save": 6, "prompt_key": base_name,
         "attrib": {"id_task": 6, "n_tokens": 90, "verified": True,
                    "ts": 1},
         "ts": 1},
    ]})
    await sc.gate(
        model="", effort="", conversation_id=78,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    await sc.flush(
        model="", effort="", conversation_id=78,
        system_prompt=SP, tools=TOOLS, history=None,
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    conv = next(b for b in ledger["bins"] if b["file"] == "conv-78.bin")
    assert "chain_key" not in conv and "chain_len" not in conv


@pytest.mark.asyncio
async def test_gate_falls_back_to_base_after_compaction_fold(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """THE #1179 bug, end to end: the ledger's conv bin was saved over
    the full pre-fold prefix; the replay after the fold is [summary +
    recent tail]. The gate must NOT restore the conv bin - the BASE
    fallback is the only valid prefix."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API, PRESET, SP, TOOLS)
    hist = _hist(8)
    key, n = sc.chain_key_of(hist)
    _seed(tmp_path, base_name, {
        "file": "conv-79.bin", "kind": "turn", "conversation_id": 79,
        "n_tokens": 5000, "n_written": 50000, "boot": "bootA",
        "id_task_at_save": 7, "prompt_key": base_name,
        "chain_key": key, "chain_len": n, "ts": 1,
    })
    # The fold: summary injected, old rows dropped.
    folded = (
        [{"role": "user", "content": "<compacted_history>the summary</compacted_history>"}]
        + hist[-3:]
    )
    await sc.gate(
        model="", effort="", conversation_id=79,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=folded,
    )
    restores = [f for u, f in router.posts if "action=restore" in u]
    assert restores == [base_name], (
        f"the folded replay must fall back to the BASE, got {restores}"
    )


@pytest.mark.asyncio
async def test_gate_falls_back_to_base_on_unverifiable_entry(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """A pre-#1179 conv entry (no chain) must not restore either: the
    migration path is the BASE fallback, never an unverified bin."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API, PRESET, SP, TOOLS)
    _seed(tmp_path, base_name, {
        "file": "conv-80.bin", "kind": "turn", "conversation_id": 80,
        "n_tokens": 5000, "n_written": 50000, "boot": "bootA",
        "id_task_at_save": 7, "prompt_key": base_name, "ts": 1,
    })
    await sc.gate(
        model="", effort="", conversation_id=80,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=_hist(8),
    )
    restores = [f for u, f in router.posts if "action=restore" in u]
    assert restores == [base_name], router.posts


# ---------------------------------------------------------------------------
# loop.py wiring: gate and flush receive the replayed history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_passes_history_to_gate_and_flush(tmp_path, monkeypatch):
    """The chain is only as honest as the wiring: run_agent must hand the
    SAME replayed history it built for the turn to both slotcache.gate
    (hash on load) and slotcache.flush (hash on save)."""
    import backend.agent.loop as loop
    import backend.agent.slotcache as slotcache
    from backend.db.database import create_conversation

    cid = await create_conversation("1179 wiring")
    ws = str(tmp_path)

    captured: dict = {}

    async def fake_gate(**kwargs):
        captured["gate"] = kwargs

    async def fake_flush(**kwargs):
        captured["flush"] = kwargs

    monkeypatch.setattr(loop.slotcache, "gate", fake_gate)
    monkeypatch.setattr(loop.slotcache, "flush", fake_flush)

    async def fake_verifier(*a, **k):
        return {"passed": True, "error": None, "usage": None}

    monkeypatch.setattr(loop.verify, "run_completion_verifier", fake_verifier)

    class _FakeStream:
        def __init__(self, events):
            self._events = list(events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

    async def fake_chat(messages, tools=None, stream=True, model="",
                        effort=None, max_tokens=None):
        return _FakeStream(
            [{"type": "content", "text": "Done"}, {"type": "finish"}]
        )

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    agent_gen = loop.run_agent(cid, "Fix bug A", ws)
    out = []
    try:
        async for e in agent_gen:
            ev = json.loads(e)
            out.append(ev)
            if ev["type"] in {"done", "stopped"}:
                break
    finally:
        await agent_gen.aclose()

    assert "gate" in captured and "flush" in captured, (
        f"both slotcache hooks must run, got {list(captured)}"
    )
    gh = captured["gate"].get("history")
    fh = captured["flush"].get("history")
    assert isinstance(gh, list) and gh, "the gate needs the replayed history"
    assert isinstance(fh, list) and fh, "the flush needs the replayed history"
    assert gh == fh, "the same replay object feeds both sides of the hash"
    # The history is the REPLAYED conversation: the user message is in it.
    assert any(
        m.get("role") == "user" and "Fix bug A" in str(m.get("content", ""))
        for m in fh
    )


@pytest.mark.asyncio
async def test_growth_skip_never_keeps_an_unusable_checkpoint(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """CodeRabbit round 1 (outside-diff finding): the #1123 sub-threshold
    growth skip must not PIN an entry the next gate cannot use. A legacy
    entry (no chain) or a chain mismatched against the replay must be
    REWRITTEN (saving < 512 tokens of growth) even though the plain
    skip conditions hold - otherwise every cold gate holds the
    conversation on the BASE fallback until growth crosses the
    threshold."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API, PRESET, SP, TOOLS)
    hist = _hist(8)
    key, n = sc.chain_key_of(hist)
    # A LEGACY entry (no chain fields): usable by #1123's arithmetic
    # (prompt_key matches, growth under threshold), unusable by the
    # next gate's chain check.
    _seed(tmp_path, base_name, {
        "file": "conv-81.bin", "kind": "turn", "conversation_id": 81,
        "n_tokens": 5000, "n_written": 50000, "boot": "bootA",
        "id_task_at_save": 7, "prompt_key": base_name, "ts": 1,
    })
    await sc.gate(
        model="", effort="", conversation_id=81,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist,
    )
    # The turn "grew" by 100 tokens (< 512): the plain #1123 skip would
    # keep the legacy entry in place. It must save instead.
    await sc.flush(
        model="", effort="", conversation_id=81,
        system_prompt=SP, usage={"prompt_tokens": 5100}, tools=TOOLS,
        history=hist,
    )
    saves = [f for u, f in router.posts if "action=save" in u]
    assert "conv-81.bin" in saves, (
        f"an unusable checkpoint must be rewritten, saves={saves}"
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    conv = next(b for b in ledger["bins"] if b["file"] == "conv-81.bin")
    assert conv.get("chain_key") == key and conv.get("chain_len") == n

    # The control: the SAME sub-threshold turn with a VERIFIABLE entry
    # still skips the rewrite (the #1123 behavior is intact).
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=81,
        system_prompt=SP, usage={"prompt_tokens": 5150}, tools=TOOLS,
        history=hist,
    )
    saves2 = [f for u, f in router.posts if "action=save" in u]
    assert saves2 == [], (
        f"a usable checkpoint must still skip the rewrite, saves={saves2}"
    )
