"""Issue #1247: per-provider TLS trust for https endpoints fronted with
a self-signed certificate (LAN llama.cpp behind a TLS proxy).

Design (owner ruling): a per-provider "allow self-signed" opt-in. The
default stays httpx's environment verification for EVERY provider
(including cloud); the opt-in skips verification for one provider only.
httpx verifies at client construction, so the flag must flow into every
client construction site: the pooled chat client (keyed by trust profile,
#1087/#1186 preserved), the /props probe, and both model-listing paths.
A cert-verification failure is named in the error surface.
"""
import asyncio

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
    """Records construction kwargs; get() routes to canned responses or
    raises a scripted exception."""

    instances: list["_FakeClient"] = []

    def __init__(self, *a, **kw):
        self.kwargs = kw
        _FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        exc = type(self).scripted_error
        if exc is not None:
            raise exc
        return _FakeResponse(200, {"data": []})

    scripted_error: Exception | None = None


@pytest.fixture()
def _fake_providers_client(monkeypatch):
    _FakeClient.instances = []
    _FakeClient.scripted_error = None
    monkeypatch.setattr(providers.httpx, "AsyncClient", _FakeClient)
    return _FakeClient


def test_list_models_default_verifies(_fake_providers_client):
    """No opt-in: the listing client verifies against the environment's
    CA bundle (the shipped default)."""

    async def _drive():
        return await providers.list_models("http://localhost:8080/v1")

    result = asyncio.run(_drive())
    assert result["models"] == []
    assert all(c.kwargs.get("verify") is True for c in _FakeClient.instances)


def test_list_models_insecure_skips_verification(_fake_providers_client):
    """Opt-in: the listing client for that provider is constructed with
    verify=False - the ONLY behavior change, scoped to this call."""

    async def _drive():
        return await providers.list_models(
            "https://herp.local:8444/v1", insecure=True
        )

    result = asyncio.run(_drive())
    assert result["models"] == []
    assert all(c.kwargs.get("verify") is False for c in _FakeClient.instances)


def test_list_all_models_passes_per_provider_flag(_fake_providers_client):
    """The settings refresh lists every provider in parallel: each client
    carries ITS OWN provider's flag - one insecure LAN provider never
    downgrades the hosted ones sharing the same refresh."""

    async def _drive():
        return await providers.list_all_models({
            "lan": {"api_base": "https://herp.local:8444/v1",
                    "allow_self_signed": True},
            "cloud": {"api_base": "https://api.openai.com/v1"},
        })

    result = asyncio.run(_drive())
    assert set(result["providers"]) == {"lan", "cloud"}
    flags = {c.kwargs.get("verify") for c in _FakeClient.instances}
    assert flags == {True, False}, "per-provider trust flags did not separate"
    # Every provider still got a result (the insecure one succeeded, the
    # verified one 200'd) - no provider was silently dropped.
    assert all("error" not in r for r in result["providers"].values())


def test_cert_error_is_named_in_listing(_fake_providers_client, monkeypatch):
    """A TLS verification failure in a listing reads as an actionable
    message pointing at the trust setting, not a raw httpx string."""
    _fake_providers_client.scripted_error = httpx.ConnectError(
        "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate"
    )

    async def _drive():
        return await providers.list_models("https://herp.local:8444/v1")

    result = asyncio.run(_drive())
    assert "allow self-signed certificate" in result["error"]
    assert "TLS certificate verification failed" in result["error"]


def test_chat_error_classification_names_the_cert_problem():
    """#1247 acceptance: a cert-verification failure on a provider call
    surfaces an actionable message instead of a generic connect error."""
    cfg = {"active_provider": "lan", "api_base": "https://herp.local:8444/v1"}
    err = mc._classify_connect_error(
        httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "self-signed certificate"
        ),
        cfg,
    )
    assert isinstance(err, mc.ModelError)
    assert "allow self-signed certificate" in str(err)
    assert "Settings" in str(err)


def test_chat_error_classification_keeps_non_cert_connect_errors_generic():
    """A plain connection refusal is NOT dressed up as a cert problem."""
    cfg = {"active_provider": "lan", "api_base": "http://localhost:8080/v1"}
    err = mc._classify_connect_error(
        httpx.ConnectError("Connection refused"), cfg
    )
    assert "certificate" not in str(err).lower()


def test_insecure_provider_reads_the_resolved_block():
    """_insecure_provider reads the RESOLVED call's provider block, so a
    provider::model override carries that provider's own trust setting."""
    cfg = {
        "active_provider": "lan",
        "providers": {
            "lan": {"allow_self_signed": True},
            "cloud": {},
        },
    }
    assert mc._insecure_provider(cfg) is True
    assert mc._insecure_provider({"active_provider": "cloud",
                                  "providers": cfg["providers"]}) is False
    # Missing block / missing key = verified default.
    assert mc._insecure_provider({}) is False
    assert mc._insecure_provider({"active_provider": "ghost"}) is False


def test_config_defaults_verify():
    """A provider block without the flag defaults to verifying."""
    from backend.agent.config import DEFAULT_PROVIDER

    assert DEFAULT_PROVIDER["allow_self_signed"] is False


def test_truthy_non_bool_flag_does_not_skip_verification(_fake_providers_client):
    """CodeRabbit #1255 round 1: only the literal True opts out. A
    hand-edited config storing the string "false" (truthy in Python) must
    NOT build the listing clients with verify=False and send the provider
    key over unverified TLS - the listing paths use the same
    ``is True`` rule as the chat path."""

    async def _drive():
        return await providers.list_all_models({
            "weird": {"api_base": "https://herp.local:8444/v1",
                      "allow_self_signed": "false"},
        })

    result = asyncio.run(_drive())
    assert result["providers"]["weird"]["models"] == []
    assert all(c.kwargs.get("verify") is True for c in _FakeClient.instances), \
        "a truthy non-bool flag disabled verification"