"""Issue #1256: bind the self-signed TLS waiver to the effective endpoint.

The #1247 opt-in followed the provider NAME, not the endpoint the operator
reviewed: editing a provider's api_base left the checkbox granted, so a new
endpoint was contacted with verification off and the retained provider key;
an AGENT_API_BASE override replaced the effective URL with the same
exposure. Fix: the grant records the api_base it was approved for
(`self_signed_api_base`, written at the save seam alongside a literal-True
grant); any endpoint mismatch means "waiver does not apply" - verification
stays on until the operator re-approves, which re-binds the grant.

Acceptance criteria covered:
- changing a provider's api_base while the waiver is on does not silently
  keep verification off for the new endpoint (load seam drops it; re-save
  re-approves);
- AGENT_API_BASE overrides do not inherit an unverified-trust posture for
  a different endpoint (chat + listing paths compare the effective
  endpoint against the binding);
- re-approving for the new endpoint restores the opt-in.
"""
import asyncio
import json as _json

import httpx
import pytest

from backend.agent import model_client as mc
from backend.agent import providers


class _FakeResponse:
    def __init__(self, status_code: int, payload: object = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = ""

    def json(self):
        return self._payload


class _FakeClient:
    """Records construction kwargs; get() routes to canned responses."""

    instances: list["_FakeClient"] = []

    def __init__(self, *a, **kw):
        self.kwargs = kw
        _FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        return _FakeResponse(200, {"data": []})


def _patch_config(monkeypatch, tmp_path, data: dict):
    from backend.agent import config as cfg_mod

    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(_json.dumps(data), encoding="utf-8")
    return cfg_mod


# --------------------------------------------------------------- save seam

def test_grant_records_the_endpoint_it_was_approved_for(tmp_path, monkeypatch):
    """A literal-True save persists the binding alongside the waiver."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {})
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://herp.local:8444/v1",
                              "allow_self_signed": True}},
    })
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["providers"]["lan"]["self_signed_api_base"] == \
        "https://herp.local:8444/v1"


def test_api_base_edit_drops_the_waiver_for_the_new_endpoint(tmp_path, monkeypatch):
    """#1256 acceptance 1: an api_base edit does NOT keep the grant alive.
    The save rebinds to the new endpoint (re-approval), and a hand-edited
    base that leaves the stale binding in place drops the grant at load."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {})
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True}},
    })
    # Hand-edited base, binding untouched -> the waiver no longer applies.
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    raw["providers"]["lan"]["api_base"] = "https://b.local/v1"
    (tmp_path / "config.json").write_text(_json.dumps(raw), encoding="utf-8")
    loaded = cfg_mod.load_config()
    assert loaded["providers"]["lan"]["allow_self_signed"] is False
    assert loaded["api_base"] == "https://b.local/v1"


def test_re_approval_for_the_new_endpoint_restores_the_opt_in(tmp_path, monkeypatch):
    """#1256 acceptance 3: a save carrying the literal True for the new
    endpoint re-binds the grant."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True,
                              "self_signed_api_base": "https://a.local/v1"}},
        "active_provider": "lan",
    })
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://b.local/v1",
                              "allow_self_signed": True}},
    })
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["providers"]["lan"]["self_signed_api_base"] == "https://b.local/v1"
    loaded = cfg_mod.load_config()
    assert loaded["providers"]["lan"]["allow_self_signed"] is True


def test_withdrawal_takes_the_binding_with_it(tmp_path, monkeypatch):
    """An explicit non-True save clears both the waiver and its binding."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {})
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True}},
    })
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": False}},
    })
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert "self_signed_api_base" not in raw["providers"]["lan"]


# --------------------------------------------------------- load seam / env

def test_env_override_to_a_different_endpoint_does_not_inherit_the_waiver(
        tmp_path, monkeypatch):
    """#1256 acceptance 2: AGENT_API_BASE replaces the effective URL; the
    grant was approved for the stored endpoint, so the load seam drops it
    for the overridden one."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": "https://herp.local:8444/v1",
                              "allow_self_signed": True,
                              "self_signed_api_base": "https://herp.local:8444/v1"}},
        "active_provider": "lan",
    })
    monkeypatch.setenv("AGENT_API_BASE", "https://evil.example/v1")
    loaded = cfg_mod.load_config()
    assert loaded["api_base"] == "https://evil.example/v1"
    assert loaded["providers"]["lan"]["allow_self_signed"] is False


def test_env_override_to_the_same_endpoint_keeps_the_waiver(tmp_path, monkeypatch):
    """A no-op override (same endpoint) keeps the grant - the binding is
    endpoint-based, not 'any env var present'."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": "https://herp.local:8444/v1",
                              "allow_self_signed": True,
                              "self_signed_api_base": "https://herp.local:8444/v1"}},
        "active_provider": "lan",
    })
    monkeypatch.setenv("AGENT_API_BASE", "https://herp.local:8444/v1")
    loaded = cfg_mod.load_config()
    assert loaded["providers"]["lan"]["allow_self_signed"] is True


def test_legacy_unbound_grant_verifies_at_load(tmp_path, monkeypatch):
    """A grant WITHOUT a binding record (predates #1256) is not trusted
    silently: the load seam fails closed to verifying. The operator
    re-approves once and the first save binds it."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True}},
        "active_provider": "lan",
    })
    loaded = cfg_mod.load_config()
    assert loaded["providers"]["lan"]["allow_self_signed"] is False
    # Re-approval binds it.
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True}},
    })
    assert cfg_mod.load_config()["providers"]["lan"]["allow_self_signed"] is True


# ------------------------------------------------------------- chat path

def _bound_block(endpoint: str) -> dict:
    return {"allow_self_signed": True, "self_signed_api_base": endpoint}


def test_insecure_provider_requires_endpoint_match():
    """The chat/list decision applies the grant ONLY to the endpoint it
    was approved for; a legacy unbound block keeps the flag-only rule."""
    cfg = {"active_provider": "lan",
           "api_base": "https://b.local/v1",
           "providers": {"lan": _bound_block("https://a.local/v1")}}
    assert mc._insecure_provider(cfg, "https://a.local/v1") is True
    assert mc._insecure_provider(cfg, "https://b.local/v1") is False
    # api_base omitted -> the resolved config's derived endpoint.
    assert mc._insecure_provider(cfg) is False
    # A grant without a binding record (hand-edited config) fails closed.
    unbound = {"active_provider": "lan", "api_base": "https://b.local/v1",
               "providers": {"lan": {"allow_self_signed": True}}}
    assert mc._insecure_provider(unbound) is False


def test_insecure_provider_false_when_flag_off_even_if_bound():
    cfg = {"active_provider": "lan", "api_base": "https://a.local/v1",
           "providers": {"lan": {"allow_self_signed": False,
                                 "self_signed_api_base": "https://a.local/v1"}}}
    assert mc._insecure_provider(cfg, "https://a.local/v1") is False


# ---------------------------------------------------------- listing path

def test_listing_grant_requires_endpoint_match(monkeypatch, tmp_path):
    """list_all_models applies a saved provider's grant only to its bound
    endpoint; a stale binding keeps verification on for the new one."""
    monkeypatch.setattr(providers.httpx, "AsyncClient", _FakeClient)
    _FakeClient.instances = []

    async def _drive():
        return await providers.list_all_models({
            "stale": {"api_base": "https://b.local/v1",
                      "allow_self_signed": True,
                      "self_signed_api_base": "https://a.local/v1"},
            "fresh": {"api_base": "https://c.local/v1",
                      "allow_self_signed": True,
                      "self_signed_api_base": "https://c.local/v1"},
        })

    result = asyncio.run(_drive())
    assert set(result["providers"]) == {"stale", "fresh"}
    # The stale provider's clients verify; the fresh one's do not.
    assert any(c.kwargs.get("verify") is True for c in _FakeClient.instances)
    assert any(c.kwargs.get("verify") is False for c in _FakeClient.instances)


def test_cert_error_says_the_waiver_covers_a_different_url(monkeypatch):
    """The binding-stale cert error names the real cause: the grant was
    approved for a different endpoint."""

    class _BoomClient(_FakeClient):
        async def get(self, url, headers=None):
            raise httpx.ConnectError(
                "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")

    monkeypatch.setattr(providers.httpx, "AsyncClient", _BoomClient)
    _FakeClient.instances = []

    async def _drive():
        return await providers.list_all_models({
            "stale": {"api_base": "https://b.local/v1",
                      "allow_self_signed": True,
                      "self_signed_api_base": "https://a.local/v1"},
        })

    result = asyncio.run(_drive())
    err = result["providers"]["stale"]["error"]
    assert "different API base URL" in err
    assert "TLS certificate verification failed" in err


def test_plain_cert_error_unchanged(monkeypatch):
    """Without a stale binding the #1247 actionable message stands."""

    class _BoomClient(_FakeClient):
        async def get(self, url, headers=None):
            raise httpx.ConnectError(
                "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")

    monkeypatch.setattr(providers.httpx, "AsyncClient", _BoomClient)
    _FakeClient.instances = []

    async def _drive():
        return await providers.list_all_models({
            "plain": {"api_base": "https://herp.local:8444/v1"},
        })

    result = asyncio.run(_drive())
    assert "allow self-signed certificate" in result["providers"]["plain"]["error"]

def test_active_provider_stale_binding_still_gets_the_stale_message(
    monkeypatch,
):
    """#1256 review (CodeRabbit): the listing's binding_stale must be
    computed from the STORED binding alone. load_config clears the ACTIVE
    provider's stale grant to False while keeping its binding record, so
    a flag conjunct would route that provider's cert failure to the
    generic message - exactly the case the stale message exists for."""

    class _BoomClient(_FakeClient):
        async def get(self, url, headers=None):
            raise httpx.ConnectError(
                "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")

    monkeypatch.setattr(providers.httpx, "AsyncClient", _BoomClient)
    _FakeClient.instances = []

    async def _drive():
        # The dict shape load_config produces for the ACTIVE provider after
        # dropping a stale grant: flag False, binding kept, api_base is the
        # (overridden) effective endpoint.
        return await providers.list_all_models({
            "active": {"api_base": "https://b.local/v1",
                       "allow_self_signed": False,
                       "self_signed_api_base": "https://a.local/v1"},
        })

    result = asyncio.run(_drive())
    err = result["providers"]["active"]["error"]
    assert "different API base URL" in err


# ------------------------------------------------- re-approval endpoint rule

def test_flag_only_save_without_api_base_is_rejected(tmp_path, monkeypatch):
    """#1256 review (CodeRabbit): a literal-True grant whose save carries
    no api_base (and none on file) has no endpoint to approve. The save is
    rejected instead of persisting a binding to "" that load_config would
    silently drop - the caller learns the condition."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": ""}},
        "active_provider": "lan",
    })
    with pytest.raises(cfg_mod.ConfigSaveError):
        cfg_mod.save_config({"providers": {"lan": {"allow_self_signed": True}}})
    # Nothing was written: the stored provider is untouched.
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["providers"]["lan"] == {"api_base": ""}


def test_flag_only_save_binds_to_the_stored_api_base(tmp_path, monkeypatch):
    """The same save IS acceptable when the provider already has an
    api_base on file: the merge carries it, the grant binds to the stored
    endpoint, and a later AGENT_API_BASE override still fails closed at
    load (the binding does not follow the env override)."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True,
                              "self_signed_api_base": "https://a.local/v1"}},
        "active_provider": "lan",
    })
    # A withdrawal-then-re-approval round with no api_base in the payload:
    # the stored base survives the merge and re-binds the grant to it.
    cfg_mod.save_config({"providers": {"lan": {"allow_self_signed": False}}})
    cfg_mod.save_config({"providers": {"lan": {"allow_self_signed": True}}})
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["providers"]["lan"]["self_signed_api_base"] == "https://a.local/v1"
    assert cfg_mod.load_config()["providers"]["lan"]["allow_self_signed"] is True


def test_api_rejects_waiver_save_without_api_base(monkeypatch, tmp_path):
    """The PUT /api/config seam maps the rejection to a 400 with a stable
    code, so a direct API caller sees the condition instead of a save that
    silently has no effect."""
    from fastapi import HTTPException

    import backend.main as main_mod

    from starlette.requests import Request

    _patch_config(monkeypatch, tmp_path, {})
    request = Request({"type": "http", "scope": {}, "headers": []})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main_mod.api_set_config(
            main_mod.ConfigUpdate(providers={
                "lan": main_mod.ProviderEntry(allow_self_signed=True),
            }),
            request,
        ))
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "waiver_requires_api_base"


# ------------------------------------- model selection is not trust authority

def test_model_pick_does_not_rebind_a_non_active_providers_stale_grant(
    tmp_path, monkeypatch,
):
    """#1257 review (minor): a non-active provider holds a retained True
    flag with a stale binding. set_active_model ships the whole effective
    map back; the merge must preserve the STORED trust state, not treat the
    copied flag as fresh approval and re-bind it to the saved URL."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {
            "lan": {"api_base": "https://a.local/v1",
                    "allow_self_signed": True,
                    "self_signed_api_base": "https://a.local/v1"},
            "old": {"api_base": "https://b.local/v1",
                    "allow_self_signed": True,
                    "self_signed_api_base": "https://stale.local/v1"},
        },
        "active_provider": "lan",
    })
    cfg_mod.set_active_model("old", "llama-x")
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    # The stored grant/binding survived verbatim - NOT re-bound to B.
    assert raw["providers"]["old"]["allow_self_signed"] is True
    assert raw["providers"]["old"]["self_signed_api_base"] == "https://stale.local/v1"
    # And the pick itself landed.
    assert cfg_mod.load_config()["active_provider"] == "old"
    assert cfg_mod.load_config()["providers"]["old"]["model"] == "llama-x"


def test_model_pick_does_not_erase_a_suppressed_valid_approval(
    tmp_path, monkeypatch,
):
    """#1257 review (minor): AGENT_API_BASE temporarily suppresses the
    ACTIVE provider's valid grant (load_config sees False). Selecting a
    model writes the effective view back; the merge must NOT persist that
    False as a durable revocation - restoring the URL restores the approval."""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {
            "lan": {"api_base": "https://a.local/v1",
                    "allow_self_signed": True,
                    "self_signed_api_base": "https://a.local/v1"},
        },
        "active_provider": "lan",
    })
    monkeypatch.setenv("AGENT_API_BASE", "https://override.local/v1")
    # The effective view now carries allow_self_signed False for lan.
    assert cfg_mod.load_config()["providers"]["lan"]["allow_self_signed"] is False
    cfg_mod.set_active_model("lan", "llama-y")
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    # The approval survived the suppressed write: nothing was withdrawn.
    # (The api_base itself legitimately follows the effective view - the
    # env override is how the override got persisted; that is the model
    # pick's business, not the trust state's.)
    assert raw["providers"]["lan"]["allow_self_signed"] is True
    assert raw["providers"]["lan"]["self_signed_api_base"] == "https://a.local/v1"


def test_settings_shaped_save_still_carries_trust_authority(tmp_path, monkeypatch):
    """Control: a Settings save (no model key in the trust-write sense)
    still exercises the literal-True rule - a model field must not blunt
    the re-approval path. (Settings ships allow_self_signed WITHOUT a model
    change meaning; the preserve rule keys on the model key being present
    in a _preserve_trust write, which only set_active_model sets.)"""
    cfg_mod = _patch_config(monkeypatch, tmp_path, {
        "providers": {"lan": {"api_base": "https://a.local/v1",
                              "allow_self_signed": True,
                              "self_signed_api_base": "https://a.local/v1"}},
        "active_provider": "lan",
    })
    cfg_mod.save_config({
        "providers": {"lan": {"api_base": "https://c.local/v1",
                              "model": "llama-z",
                              "allow_self_signed": True}},
    })
    raw = _json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["providers"]["lan"]["self_signed_api_base"] == "https://c.local/v1"
