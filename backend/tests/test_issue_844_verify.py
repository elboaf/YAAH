"""#844 Stage B: the completion verifier engine (prompt, parser, call)."""
import pytest

from backend.agent import verify
from backend.agent import model_client


# ------------------------------------------------------------- prompt build

def test_prompt_is_two_messages_with_untrusted_objective():
    msgs = verify.format_verification_prompt("Fix bug A", "did stuff")
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[1]["role"] == "user"
    # objective framed as untrusted data, delimited
    assert "<untrusted_objective>" in msgs[1]["content"]
    assert "<objective>\nFix bug A\n</objective>" in msgs[1]["content"]
    assert "<transcript>" in msgs[1]["content"]
    # untrusted-data wording is carried by the system prompt
    assert "user-provided data" in msgs[0]["content"]


def test_prompt_encodes_the_adversarial_audit_rules():
    system = verify.format_verification_prompt("o", "t")[0]["content"]
    # restate as deliverables + prompt-to-artifact checklist
    assert "deliverables" in system.lower() or "success criteria" in system.lower()
    assert "prompt-to-artifact" in system
    # reject proxy signals explicitly
    assert "plan" in system and "todo" in system
    assert "do not treat" in system.lower()
    # fail closed on uncertainty
    assert "in doubt" in system.lower()
    # strict output contract
    assert '"passed"' in system and '"nextAction"' in system


# ------------------------------------------------- checklist audit block (#1276)

def test_prompt_adds_checklist_block_when_items_present():
    msgs = verify.format_verification_prompt(
        "Fix bug A",
        "did stuff",
        [
            {"content": "Pause the video", "status": "pending", "priority": "high"},
            {"content": "Close the tab", "status": "completed", "priority": "low"},
        ],
    )
    user = msgs[1]["content"]
    assert "<checklist>" in user
    assert "- [pending] Pause the video" in user
    assert "- [completed] Close the tab" in user
    # the block frames itself as untrusted data with the evidence rule
    assert "UNTRUSTED" in msgs[0]["content"] or "untrusted" in msgs[0]["content"].lower()
    assert "CONCRETE transcript evidence" in user or "CONCRETE transcript" in msgs[0]["content"]
    # the checklist instructions (audit rule + owedItems) ride the system
    # prompt ONLY on the checklist path (#1276 review)
    assert "Audit the checklist" in msgs[0]["content"]
    assert "owedItems" in msgs[0]["content"]
    # the checklist-path schema is coherent: the base three-key contract
    # stands, and the ONE extra key (owedItems) is explicitly permitted on
    # a checklist-item failure - the model is never told "exactly three
    # keys" while also required to emit a fourth (#1280 review).
    system = msgs[0]["content"]
    assert "EXACTLY these three keys" in system
    assert "extra key" in system and "owedItems" in system


def test_no_checklist_prompt_matches_base_fixtures():
    # #1280 review: the no-checklist prompt is compared against INDEPENDENT
    # base fixtures (the #844 prompt captured from the merge-base module),
    # not against the current constant - a future edit to either message
    # fails this test even when it edits the constant and the comparison
    # target together.
    import json as _json
    from pathlib import Path

    fixture = (
        Path(__file__).parent / "fixtures" / "issue_844_base_prompt.json"
    )
    base = _json.loads(fixture.read_text(encoding="utf-8"))
    msgs = verify.format_verification_prompt("Fix bug A", "did stuff")
    assert msgs[0]["content"] == base["system"]
    assert msgs[1]["content"] == base["user"]
    # the fixture is the merge-base shape: its only "checklist" wording is
    # the base prompt's own "prompt-to-artifact checklist" (rule 2) and the
    # proxy-signal rejection (rule 4) - no audit-rule vocabulary.
    low = base["system"].lower()
    assert "audit the checklist" not in low
    assert "oweditems" not in low


def test_checklist_render_is_bounded():
    # #1276 review: the rendered checklist block has an explicit budget -
    # item count capped, per-item text clipped with a truncation mark, and
    # the omitted tail is marked so the verifier never reads a dropped item
    # as completed work.
    many = [
        {"content": f"item {i}", "status": "pending", "priority": "low"}
        for i in range(verify._MAX_CHECKLIST_ITEMS + 5)
    ]
    out = verify._render_checklist(many)
    item_lines = [l for l in out.splitlines() if l.startswith("- [")]
    assert len(item_lines) == verify._MAX_CHECKLIST_ITEMS
    assert "more item(s) omitted" in out

    long_item = [
        {"content": "x" * (verify._MAX_ITEM_CONTENT_CHARS + 50),
         "status": "pending", "priority": "low"}
    ]
    out = verify._render_checklist(long_item)
    line = out.splitlines()[0]
    assert "…" in line
    assert "x" * (verify._MAX_ITEM_CONTENT_CHARS + 1) not in line


def test_prompt_without_checklist_is_unchanged():
    # An empty / absent / malformed-only checklist adds no block AND no
    # checklist instructions - the #844 prompt shape stays byte-identical on
    # BOTH messages (prefix stability; the system prompt never asks the model
    # to audit a checklist that was not rendered).
    base = verify.format_verification_prompt("Fix bug A", "did stuff")
    empty = verify.format_verification_prompt("Fix bug A", "did stuff", [])
    malformed = verify.format_verification_prompt(
        "Fix bug A", "did stuff", ["not a dict", {"content": "", "status": "pending"}]
    )
    assert base == empty == malformed
    assert "<checklist>" not in base[1]["content"]
    # The checklist-audit rule and the owedItems key never ride the
    # no-checklist system prompt.
    assert "Audit the checklist" not in base[0]["content"]
    assert "owedItems" not in base[0]["content"]
    # The no-checklist system prompt is byte-identical to the #844 shape:
    # exactly the _SYSTEM_PROMPT constant (the base module the PR edited).
    assert base[0]["content"] == verify._SYSTEM_PROMPT


def test_prompt_checklist_skips_malformed_items():
    msgs = verify.format_verification_prompt(
        "o", "t",
        [{"content": "ok item", "status": "pending", "priority": "low"},
         {"content": "", "status": "pending", "priority": "low"},
         "not a dict", None],
    )
    assert "- [pending] ok item" in msgs[1]["content"]
    assert msgs[1]["content"].count("\n- [") == 1


def test_parse_extracts_owed_items():
    r = verify.parse_verification_result(
        '{"passed": false, "reason": "owed", "nextAction": "pause it",'
        ' "owedItems": ["Pause the video", "Close the tab"]}'
    )
    assert r["passed"] is False
    assert r["owedItems"] == ["Pause the video", "Close the tab"]


def test_parse_owed_items_absent_by_default():
    r = verify.parse_verification_result('{"passed": true, "reason": "ok", "nextAction": ""}')
    assert "owedItems" not in r


def test_parse_owed_items_coerces_string_and_caps():
    r = verify.parse_verification_result(
        '{"passed": false, "reason": "owed", "nextAction": "x",'
        ' "owedItems": "Pause the video"}'
    )
    assert r["owedItems"] == ["Pause the video"]
    big = [f"item {i}" for i in range(50)]
    r2 = verify.parse_verification_result(
        '{"passed": false, "reason": "x", "nextAction": "y",'
        ' "owedItems": [' + ",".join(f'"{s}"' for s in big) + "]}"
    )
    assert len(r2["owedItems"]) == verify._MAX_OWED_ITEMS


# ----------------------------------------------------------------- parsing

def test_parse_bare_json_verdict():
    r = verify.parse_verification_result('{"passed": true, "reason": "ok", "nextAction": ""}')
    assert r == {"passed": True, "reason": "ok", "nextAction": ""}


def test_parse_json_in_code_fence_with_prose():
    text = (
        "Here is my verdict:\n```json\n"
        '{"passed": false, "reason": "file missing", "nextAction": "create config.py"}\n'
        "```\nHope that helps."
    )
    r = verify.parse_verification_result(text)
    assert r["passed"] is False
    assert r["reason"] == "file missing"
    assert r["nextAction"] == "create config.py"


def test_parse_defaults_missing_next_action():
    r = verify.parse_verification_result('{"passed": false, "reason": "x"}')
    assert r["passed"] is False
    assert r["nextAction"] == verify._DEFAULT_NEXT_ACTION


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "no json here at all",
        '{"reason": "no passed field"}',   # passed missing -> infra error
        "```",                              # only a fence, no object
    ],
)
def test_parse_infra_failures_fail_open(raw):
    r = verify.parse_verification_result(raw)
    assert r.get("error") is True


def test_parse_coerces_non_bool_passed():
    assert verify.parse_verification_result('{"passed": "true"}')["passed"] is True
    assert verify.parse_verification_result('{"passed": 0}')["passed"] is False
    assert verify.parse_verification_result('{"passed": 1}')["passed"] is True


def test_parse_loose_keys_when_json_not_clean():
    text = 'passed: true, reason: "looks done", nextAction: "nothing"'
    r = verify.parse_verification_result(text)
    assert r["passed"] is True
    assert r["reason"] == "looks done"


# -------------------------------------------------------------- the call

def _fake_chat_factory(verdict_text):
    async def _chat(messages, tools=None, stream=False, model="", effort=None, max_tokens=None):
        # the verifier must be tool-less
        assert tools is None
        assert stream is False
        return {"choices": [{"message": {"content": verdict_text}}]}
    return _chat


@pytest.mark.asyncio
async def test_run_verifier_success(monkeypatch):
    monkeypatch.setattr(
        model_client, "chat", _fake_chat_factory('{"passed": true, "reason": "done", "nextAction": ""}')
    )
    r = await verify.run_completion_verifier("do X", "did X")
    assert r == {"passed": True, "reason": "done", "nextAction": ""}


@pytest.mark.asyncio
async def test_run_verifier_provider_error_fails_open(monkeypatch):
    async def _chat(messages, tools=None, stream=False, model="", effort=None, max_tokens=None):
        raise model_client.ModelError("500 server error")
    monkeypatch.setattr(model_client, "chat", _chat)
    r = await verify.run_completion_verifier("do X", "did X")
    # fail open: an infra error is NOT a failed verdict
    assert r.get("error") is True
    assert "passed" not in r


@pytest.mark.asyncio
async def test_run_verifier_bad_output_fails_open(monkeypatch):
    monkeypatch.setattr(
        model_client, "chat", _fake_chat_factory("garbage, no verdict")
    )
    r = await verify.run_completion_verifier("do X", "did X")
    assert r.get("error") is True


@pytest.mark.asyncio
async def test_run_verifier_returns_a_real_failed_verdict(monkeypatch):
    monkeypatch.setattr(
        model_client,
        "chat",
        _fake_chat_factory('{"passed": false, "reason": "no evidence", "nextAction": "write the file"}'),
    )
    r = await verify.run_completion_verifier("do X", "claimed done")
    assert r["passed"] is False
    assert r["nextAction"] == "write the file"
