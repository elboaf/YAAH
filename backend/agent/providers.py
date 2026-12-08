"""Provider presets and model discovery for OpenAI-compatible servers.

Covers local stacks (Ollama, LM Studio, llama.cpp server, ninfer) and
hosted providers (OpenAI, OpenRouter). All speak the OpenAI /v1 protocol.
"""
import re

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

# #1079: the wire-side mirror of the build-shipped curated table in
# src/thoughtLevels.ts (CURATED_TABLE + FAMILY_PATTERNS). The picker and
# the payload builder must agree on which effort values a model family
# confirms, or a stale stored pick (e.g. claude's retired "max") rides
# to the wire verbatim and 400s every turn. KEEP IN SYNC with
# src/thoughtLevels.ts: same rows, same order, same first-match-wins
# pattern order (specific families precede the generic OpenAI ladder).
CURATED_EFFORT_TABLE: dict[str, list[str]] = {
    "qwen": ["off", "low", "medium", "xhigh"],
    "gpt-oss": ["off", "minimal", "low", "medium", "high"],
    # #1046: claude stops at HIGH - "max"/"xhigh" ride a DIFFERENT wire
    # channel (Anthropic's output_config.effort); YAAH's only channel is
    # the OpenAI-compatible reasoning_effort, whose documented claude
    # values are minimal/low/medium/high.
    "claude": ["off", "low", "medium", "high"],
    "openai": ["off", "minimal", "low", "medium", "high"],
    "o3-mini": ["low", "medium", "high"],
    "gemini": ["off", "low", "medium", "high"],
    "deepseek-r1": ["off", "low", "medium", "high"],
}

# Family regexes, applied to the model id in order - FIRST match wins,
# mirroring src/thoughtLevels.ts exactly (case-insensitive there and
# here).
_FAMILY_PATTERNS: list[tuple[str, str]] = [
    (r"qwen", "qwen"),
    (r"gpt-oss", "gpt-oss"),
    (r"claude", "claude"),
    (r"o3-mini", "o3-mini"),
    (r"^(openai/)?(gpt-|o[1-9])", "openai"),
    (r"gemini|gemma", "gemini"),
    (r"deepseek-r1", "deepseek-r1"),
]


def curated_effort_levels(model_id: str) -> list[str] | None:
    """The build-shipped curated ladder for a model's family, or None
    when the family is unknown (blind tier).

    None means "the build knows nothing about this model" - callers must
    treat it as a directive, not a guarantee, and never drop a pick on
    that basis (ADR 0029: the blind ladder is a directive; dropping on
    unknown would regress every local llama.cpp pick the curated table
    does not know).
    """
    if not model_id:
        return None
    for pattern, family in _FAMILY_PATTERNS:
        if re.search(pattern, model_id, re.IGNORECASE):
            return list(CURATED_EFFORT_TABLE[family])
    return None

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


async def _fetch_props_caps(api_base: str, api_key: str) -> dict | None:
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
        async with httpx.AsyncClient(timeout=PROPS_TIMEOUT) as client:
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

    async def one(api_base: str, api_key: str) -> dict:
        try:
            async with httpx.AsyncClient(timeout=LIST_TIMEOUT) as client:
                r = await client.get(
                    f"{api_base.rstrip('/')}/models",
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                )
            if r.status_code != 200:
                return {"models": [], "error": f"HTTP {r.status_code}"}
            # #1027: probe the server's chat-template caps alongside the
            # catalog — llama.cpp answers /props; hosted providers 404 and
            # the probe stays silent (None).
            caps = await _fetch_props_caps(api_base, api_key)
            model_info = _model_info(
                r.json().get("data", []), _effort_levels_from_caps(caps)
            )
            models = sorted(item["id"] for item in model_info)
            return {"models": models, "model_info": sorted(model_info, key=lambda item: item["id"])}
        except (httpx.HTTPError, ValueError) as e:
            return {"models": [], "error": str(e)}

    results = await asyncio.gather(
        *(one(p["api_base"], p.get("api_key") or "") for p in providers.values())
    )
    return {"providers": dict(zip(providers.keys(), results))}


async def list_models(api_base: str, api_key: str = "") -> dict:
    """Query {api_base}/models. Returns {'models': [id...]} or {'error'}."""
    url = f"{api_base.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            return {"error": f"HTTP {r.status_code}", "models": []}
        # #1027: same /props probe as list_all_models — this path serves
        # the single-provider refresh.
        caps = await _fetch_props_caps(api_base, api_key)
        model_info = _model_info(
            r.json().get("data", []), _effort_levels_from_caps(caps)
        )
        models = sorted(item["id"] for item in model_info)
        return {"models": models, "model_info": sorted(model_info, key=lambda item: item["id"])}
    except (httpx.HTTPError, ValueError) as e:
        return {"error": str(e), "models": []}

