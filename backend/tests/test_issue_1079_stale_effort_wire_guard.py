"""Issue #1079: a thought-level pick stored BEFORE the #1046 claude fix
(e.g. `max` or `xhigh`) must not ride to the wire verbatim. The picker
reset rule only fires on a model switch, so an already-stored stale value
needs a wire-side guard: _build_payload drops a reasoning_effort that the
model family's curated ladder does not confirm (the build-shipped mirror
of src/thoughtLevels.ts). Unknown family = blind tier = directive: the
pick still rides (ADR 0029), so local llama.cpp picks keep working."""
from backend.agent.model_client import _build_payload
from backend.agent.providers import curated_effort_levels


def _cfg(model: str, effort=None):
    cfg = {
        "model": model,
        "api_base": "http://x",
        "api_key": "",
        "providers": {"p": {}},
    }
    if effort is not None:
        cfg["reasoning_effort"] = effort
    return cfg


# --- the curated-table mirror agrees with the frontend table ---

def test_curated_mirror_claude_stops_at_high():
    assert curated_effort_levels("claude-3.5-sonnet") == ["off", "low", "medium", "high"]
    # OpenRouter-style ids carry the anthropic/ prefix (frontend regex too).
    assert curated_effort_levels("anthropic/claude-opus-4") == ["off", "low", "medium", "high"]


def test_curated_mirror_o3_mini_beats_generic_openai():
    # FIRST match wins, specific families precede the generic ladder.
    assert curated_effort_levels("o3-mini") == ["low", "medium", "high"]
    assert curated_effort_levels("gpt-5") == ["off", "minimal", "low", "medium", "high"]


def test_curated_mirror_unknown_is_none():
    assert curated_effort_levels("my-local-llama-build") is None
    assert curated_effort_levels("") is None


# --- the wire guard: stale values drop, confirmed values ride ---

def test_stale_max_on_claude_is_dropped_not_sent():
    # The exact #1079 scenario: a pick saved before #1046.
    payload = _build_payload(_cfg("claude-3.5-sonnet", "max"), None, False)
    assert "reasoning_effort" not in payload


def test_stale_xhigh_on_claude_is_dropped_not_sent():
    payload = _build_payload(_cfg("anthropic/claude-opus-4", "xhigh"), None, False)
    assert "reasoning_effort" not in payload


def test_confirmed_claude_level_still_rides():
    payload = _build_payload(_cfg("claude-3.5-sonnet", "high"), None, False)
    assert payload["reasoning_effort"] == "high"


def test_unknown_model_keeps_directive_semantics():
    # Blind tier: the ladder is a directive, not a guarantee - an unknown
    # family must NOT drop the pick (would regress every local llama.cpp
    # pick the curated table does not know; #1027_rejected_level and
    # test_reasoning_effort pin the server-400 path for those).
    payload = _build_payload(_cfg("my-local-llama", "medium"), None, False)
    assert payload["reasoning_effort"] == "medium"
    # qwen's curated ladder carries xhigh - a confirmed pick rides there.
    assert _build_payload(_cfg("qwen3-local", "xhigh"), None, False)["reasoning_effort"] == "xhigh"


def test_blank_and_default_unchanged():
    assert "reasoning_effort" not in _build_payload(_cfg("claude-3.5-sonnet"), None, False)
    assert "reasoning_effort" not in _build_payload(_cfg("claude-3.5-sonnet", ""), None, False)


def test_guard_is_case_and_space_normalized_before_check():
    # " Max " normalizes to "max" (existing rule) and THEN drops.
    assert "reasoning_effort" not in _build_payload(_cfg("claude-3.5-sonnet", " Max "), None, False)
    assert _build_payload(_cfg("claude-3.5-sonnet", " HIGH "), None, False)["reasoning_effort"] == "high"
