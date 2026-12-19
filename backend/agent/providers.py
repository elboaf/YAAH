"""Provider presets and model discovery for OpenAI-compatible servers.

Covers local stacks (Ollama, LM Studio, llama.cpp server, ninfer) and
hosted providers (OpenAI, OpenRouter). All speak the OpenAI /v1 protocol.
"""
import httpx

# name -> (default api_base, default model, needs_api_key, supports_tools)
PRESETS = {
    "ollama": {
        "api_base": "http://localhost:11434/v1",
        "model": "llama3.2",
        "needs_api_key": False,
        "supports_tools": True,
    },
    "lmstudio": {
        "api_base": "http://localhost:1234/v1",
        "model": "local-model",
        "needs_api_key": False,
        "supports_tools": True,
    },
    "llamacpp": {
        "api_base": "http://localhost:8080/v1",
        "model": "local-model",
        "needs_api_key": False,
        # llama.cpp server tool support depends on build/flags; probe it
        "supports_tools": None,
    },
    "ninfer": {
        "api_base": "http://localhost:8084/v1",
        "model": "local-model",
        "needs_api_key": False,
        # Like llama.cpp: tool support depends on engine flags; probe it.
        "supports_tools": None,
        # #799: the engine resolves omitted sampling fields to the
        # model-registered defaults and its answer (post-thinking) phase
        # then inherits the thinking-phase sampler. The cooled default is
        # visible here so preset-born blocks carry it; the runtime default
        # (model_client.NINFER_DEFAULT_POST_THINKING) backstops blocks
        # without the key either way.
        "post_thinking": {"temperature": 0.2},
    },
    "openai": {
        "api_base": "https://api.openai.com/v1",
        "model": "gpt-4o",
        "needs_api_key": True,
        "supports_tools": True,
    },
    "openrouter": {
        "api_base": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "needs_api_key": True,
        "supports_tools": True,
    },
}


LIST_TIMEOUT = 4.0  # seconds per provider (Q8 lean)
PROPS_TIMEOUT = 3.0  # seconds for the /props capability probe (#1027)


def _verify(insecure: bool):
    """#1247: httpx trust for a probe/list client. Default True (verify
    against the environment's CA bundle); a provider block's
    allow_self_signed opt-in passes False. Verification stays the default
    everywhere - the opt-in is strictly per provider."""
    return not insecure


def _provider_cert_error(e: Exception, binding_stale: bool = False) -> str:
    """#1247: name a TLS verification failure in provider listings, so the
    Settings error surface says what to do about it. #1256: when the
    provider's waiver was bound to a DIFFERENT endpoint (the api_base
    changed without re-approval), say that instead - re-enabling is the
    re-approval that re-binds the grant."""
    text = str(e)
    if "certificate" in text.lower():
        if binding_stale:
            return (
                "TLS certificate verification failed - the self-signed "
                "waiver for this provider was approved for a different API "
                f"base URL ({text})"
            )
        return (
            "TLS certificate verification failed - if this endpoint uses a "
            "self-signed certificate, enable \"allow self-signed certificate\" "
            f"for that provider ({text})"
        )
    return text

# #1027 (ADR 0029): llama.cpp's template probe never lists "off" — it is
# the disable-thinking request (off/none) the server parses before the
# template runs. Off is a level by definition, so detected lists carry it.
OFF_LEVEL = "off"


def _server_root(api_base: str) -> str:
    """Strip a terminal /v1 so root-served endpoints are found.

    llama.cpp registers /props at the SERVER ROOT while /v1/models is
    valid — a provider configured with api_base .../v1 would otherwise be
    probed at /v1/props and silently read as unknown. Same re-base the
    vision.py rule uses. Bases without the suffix pass through untouched.
    """
    root = api_base.rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    return root


async def _fetch_props_caps(api_base: str, api_key: str, insecure: bool = False) -> dict | None:
    """Read llama.cpp's chat-template capability caps from GET /props.

    Modern llama.cpp servers probe the chat template at startup and publish
    ``chat_template_caps`` with ``reasoning_effort_levels`` (the effort
    values the template renders distinctly, lowest to highest) and
    ``reasoning_effort_rejected`` (the ones it answers with a 400).

    Returns None when the server is not llama.cpp (no /props, an error, a
    non-object body, or no caps block): unknown means unknown, never
    "unsupported" — older builds drop an incoming reasoning_effort
    silently. A malformed 200 (list, null, scalar) must NOT raise: the
    model listing already succeeded and stays available.
    """
    url = f"{_server_root(api_base)}/props"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=PROPS_TIMEOUT, verify=_verify(insecure)) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, dict):
            return None
        caps = data.get("chat_template_caps")
        return caps if isinstance(caps, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def _effort_levels_from_caps(caps: dict | None) -> list[str] | None:
    """Server-detected effort levels from /props caps, or None when the
    server advertises nothing usable.

    Levels minus rejected, lowest to highest, with Off always available
    (the server parses off/none before the template runs). An empty or
    malformed level list — or a template that does not use reasoning_effort
    at all — is unknown, not an empty answer.
    """
    if not caps or caps.get("supports_reasoning_effort") is not True:
        return None
    levels = caps.get("reasoning_effort_levels")
    rejected = caps.get("reasoning_effort_rejected")
    if not isinstance(levels, list):
        return None
    rejected_set = {v for v in rejected if isinstance(v, str)} if isinstance(rejected, list) else set()
    clean = [
        v for v in levels
        if isinstance(v, str) and v and v not in rejected_set and v != "none"
    ]
    if not clean:
        return None
    return [OFF_LEVEL] + list(dict.fromkeys(clean))


def _model_info(models: object, detected_effort_levels: list[str] | None = None) -> list[dict]:
    """Normalize model ids and reasoning effort metadata from /models.

    OpenRouter publishes exact supported efforts under ``reasoning``. Other
    OpenAI-compatible catalogs may publish only ``supported_parameters``;
    that confirms the parameter exists but does not enumerate valid values,
    so no effort choices can safely be offered. Catalogs with no capability
    metadata are unknown, not evidence that the model supports reasoning.
    """
    if not isinstance(models, list):
        return []
    result = []
    for model in models:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"]:
            continue
        reasoning = model.get("reasoning")
        efforts = reasoning.get("supported_efforts") if isinstance(reasoning, dict) else None
        if isinstance(efforts, list):
            efforts = list(dict.fromkeys(v for v in efforts if isinstance(v, str) and v))
        else:
            efforts = []
        parameters = model.get("supported_parameters")
        supports_reasoning = bool(efforts) or bool(reasoning) or (
            isinstance(parameters, list) and "reasoning_effort" in parameters
        )
        result.append(
            {
                "id": model["id"],
                "reasoning_efforts": efforts,
                "supports_reasoning": supports_reasoning,
                # #1027 (ADR 0029): server-detected levels outrank every
                # other source. /props describes the ONE model a local
                # server hosts, so every catalog id gets the same caps;
                # hosted catalogs never probe and stay None.
                "detected_effort_levels": detected_effort_levels,
            }
        )
    return result


async def list_all_models(providers: dict) -> dict:
    """Query every configured provider in parallel.

    Returns {'providers': {name: {'models': [...], 'error'?: str}},
    'model': active_model}. Keys never leave the backend.
    """
    import asyncio

    async def one(api_base: str, api_key: str, insecure: bool = False,
                  binding_stale: bool = False) -> dict:
        try:
            async with httpx.AsyncClient(timeout=LIST_TIMEOUT, verify=_verify(insecure)) as client:
                r = await client.get(
                    f"{api_base.rstrip('/')}/models",
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                )
            if r.status_code != 200:
                return {"models": [], "error": f"HTTP {r.status_code}"}
            # #1027: probe the server's chat-template caps alongside the
            # catalog — llama.cpp answers /props; hosted providers 404 and
            # the probe stays silent (None).
            caps = await _fetch_props_caps(api_base, api_key, insecure)
            model_info = _model_info(
                r.json().get("data", []), _effort_levels_from_caps(caps)
            )
            models = sorted(item["id"] for item in model_info)
            return {"models": models, "model_info": sorted(model_info, key=lambda item: item["id"])}
        except (httpx.HTTPError, ValueError) as e:
            return {"models": [], "error": _provider_cert_error(e, binding_stale)}

    results = await asyncio.gather(
        *(
            one(
                p["api_base"],
                p.get("api_key") or "",
                # Literal-True check, matching the chat path
                # (model_client._insecure_provider): a hand-edited config
                # storing a truthy non-bool ("false") must NOT disable
                # verification and send the provider key over unverified
                # TLS (CodeRabbit review, #1255 round 1).
                # #1256: the grant is endpoint-bound - it applies only to
                # the api_base it was approved for (self_signed_api_base).
                # A binding record that differs from this provider's
                # stored api_base means the endpoint changed and nobody
                # re-approved it: verification stays on. A grant WITHOUT
                # a binding record (hand-edited config) fails closed the
                # same way - the load seam already drops those.
                p.get("allow_self_signed") is True
                and p.get("self_signed_api_base") == p.get("api_base"),
                # #1256 review: computed from the STORED BINDING alone. The
                # flag conjunct was wrong exactly where it matters: for the
                # ACTIVE provider, load_config already cleared a stale grant
                # to False (config.py) while keeping the stored binding, so
                # requiring `allow_self_signed is True` here would send that
                # provider's cert failure down the generic message instead
                # of the different-base one. Non-active providers keep the
                # flag either way, so dropping the conjunct changes nothing
                # there.
                binding_stale=(
                    isinstance(p.get("self_signed_api_base"), str)
                    and p.get("self_signed_api_base") != p.get("api_base")
                ),
            )
            for p in providers.values()
        )
    )
    return {"providers": dict(zip(providers.keys(), results))}


async def list_models(api_base: str, api_key: str = "", insecure: bool = False) -> dict:
    """Query {api_base}/models. Returns {'models': [id...]} or {'error'}."""
    url = f"{api_base.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=5, verify=_verify(insecure)) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            return {"error": f"HTTP {r.status_code}", "models": []}
        # #1027: same /props probe as list_all_models — this path serves
        # the single-provider refresh.
        caps = await _fetch_props_caps(api_base, api_key, insecure)
        model_info = _model_info(
            r.json().get("data", []), _effort_levels_from_caps(caps)
        )
        models = sorted(item["id"] for item in model_info)
        return {"models": models, "model_info": sorted(model_info, key=lambda item: item["id"])}
    except (httpx.HTTPError, ValueError) as e:
        return {"error": _provider_cert_error(e), "models": []}

