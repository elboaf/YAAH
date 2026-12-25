"""Context-window resolution for the per-session context readout.

Resolution order (first hit wins):
1. Settings override for the exact model id (config.context_window_overrides)
2. The provider's own report (Ollama /api/show, probed and cached)
3. The llama.cpp router's /v1/models launch args (--ctx-size, cached)
4. A built-in table of well-known model families (prefix match)
5. None — the UI shows tokens without the % / bar

For a llama.cpp router the reported value is the PER-SLOT window: the router
splits `--ctx-size` across `--parallel` slots, so a single request runs
`ctx-size / parallel` (#1156).

Everything is best-effort by design: a wrong or missing number only costs
the percentage display, never the exact token count (which comes from the
API's usage.prompt_tokens).
"""
import logging
import time

import httpx

log = logging.getLogger("yaah.context")

# model-id prefix (lowercased) -> context window in tokens. The FIRST match
# wins, so more specific families go first. Cover the majors and common
# local families; unknown models simply fall through to None.
_KNOWN_WINDOWS: list[tuple[str, int]] = [
    # OpenAI — most specific first
    ("gpt-4.1", 1_000_000),
    ("o3", 200_000),
    ("o4-mini", 200_000),
    ("o1", 200_000),
    ("gpt-4o", 128_000),
    ("gpt-4.5", 128_000),
    ("gpt-4-turbo", 128_000),
    ("gpt-4", 8_192),
    ("gpt-3.5-turbo", 16_385),
    # Anthropic via OpenAI-compatible gateways (OpenRouter etc.)
    ("anthropic/claude-opus-4", 200_000),
    ("anthropic/claude-sonnet-4", 200_000),
    ("anthropic/claude-3.7", 200_000),
    ("anthropic/claude-3.5", 200_000),
    ("anthropic/claude-3", 200_000),
    ("claude-opus-4", 200_000),
    ("claude-sonnet-4", 200_000),
    ("claude-3.7", 200_000),
    ("claude-3.5", 200_000),
    ("claude-3", 200_000),
    # Google
    ("gemini-2.5-pro", 1_048_576),
    ("gemini-2.5-flash", 1_048_576),
    ("gemini-2.0", 1_048_576),
    ("gemini-1.5-pro", 2_097_152),
    ("gemini-1.5", 8_192),
    # Meta Llama (Ollama-style bare ids and OpenRouter namespaced ones)
    ("llama4", 128_000),
    ("llama3.3", 128_000),
    ("llama3.2", 128_000),
    ("llama3.1", 128_000),
    ("llama3", 8_192),
    # Mistral
    ("mistral-large", 128_000),
    ("mistral-medium", 128_000),
    ("mistral-small", 128_000),
    ("mixtral", 32_768),
    ("codestral", 256_000),
    # Other locals
    ("qwen3", 128_000),
    ("qwen2.5", 128_000),
    ("deepseek-r1", 128_000),
    ("deepseek-chat", 64_000),
    ("deepseek-reasoner", 64_000),
    ("phi-4", 128_000),
    ("phi-3", 128_000),
    ("gemma3", 128_000),
    ("gemma2", 8_192),
]

# Ollama /api/show results, cached per model id (context_length never
# changes while the server runs unless the user re-creates the model —
# a backend restart refreshes it).
_show_cache: dict[str, int | None] = {}
_SHOW_TTL = 300.0
_show_cached_at: dict[str, float] = {}

# llama.cpp router /v1/models results, cached the same way (launch args
# are fixed per loaded instance; #578).
_router_cache: dict[str, int | None] = {}
_router_cached_at: dict[str, float] = {}


# #1191: the context window the SERVER taught us. When a request is
# rejected for size, the error carries the true limit (llama.cpp n_ctx,
# OpenAI's maximum, Anthropic's limit); a provider that reports no window
# through any probe never answers the pre-call check, so the first overflow
# error becomes the window. In memory only, same lifetime as the probe
# caches below - a backend restart refreshes it by probing again. An
# explicit Settings override always wins (get_context_window checks it
# first); the learned value never replaces it.
_learned_cache: dict[str, int] = {}


def learn_context_window(api_base: str, model: str, window: int) -> None:
    """Record the context window a provider rejection taught us (#1191).

    Keyed by (endpoint, model) - the same identity rule as the probe
    caches - so two providers exposing the same bare model id with
    different windows never share an entry. Best-effort by contract: a
    wrong value only moves the fold trigger, and the next overflow error
    re-teaches the true limit.
    """
    if not model or not window or window <= 0:
        return
    _learned_cache[_cache_key(api_base, model)] = int(window)


def learned_context_window(api_base: str, model: str) -> int | None:
    """The window a previous rejection taught for (endpoint, model), or None."""
    if not model:
        return None
    return _learned_cache.get(_cache_key(api_base, model))


def reset_learned_windows() -> None:
    """Drop every learned window (test seam)."""
    _learned_cache.clear()


def _from_table(model: str | None) -> int | None:
    if not model:
        return None
    m = model.lower()
    for prefix, window in _KNOWN_WINDOWS:
        if m.startswith(prefix):
            return window
    return None


async def _from_ollama(api_base: str, api_key: str, model: str) -> int | None:
    """Ollama's OpenAI-compatible shim doesn't expose context length via
    /v1/models, but its native /api/show reports context_length. Only worth
    trying on Ollama-shaped bases; any failure just means 'unknown'."""
    if ":11434" not in api_base:
        return None
    now = time.monotonic()
    key = _cache_key(api_base, model)
    if key in _show_cache and now - _show_cached_at.get(key, 0) < _SHOW_TTL:
        return _show_cache[key]
    native = api_base.split("/v1")[0].rstrip("/")
    result: int | None = None
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            r = await client.post(
                f"{native}/api/show",
                json={"model": model},
                headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            )
        if r.status_code == 200:
            info = r.json().get("info") or {}
            # Newer Ollama nests it as model_info.<family>.context_length
            for v in info.values():
                if isinstance(v, dict) and v.get("context_length"):
                    result = int(v["context_length"])
                    break
            if result is None and info.get("context_length"):
                result = int(info["context_length"])
    except (httpx.HTTPError, ValueError, TypeError):
        result = None
    _show_cache[key] = result
    _show_cached_at[key] = now
    if result:
        log.info("context window for %s from ollama /api/show: %d", model, result)
    return result


async def _from_llamacpp_router(api_base: str, api_key: str, model: str) -> int | None:
    """llama.cpp's router exposes each catalog model's launch args on
    /v1/models entries (status.args / status.preset); the --ctx-size value
    there is the loaded server's real n_ctx (#578). The /props endpoint on
    a router reports the ROUTER's n_ctx (0), not the models', so the
    catalog is the first source. Non-router bases (no status.args shape)
    just miss; any failure means 'unknown'.

    #1307: a status-less catalog entry (same flat shape #1304 lives on)
    used to bail here and return None, so every window probe missed and
    the compaction drip never fired proactively. Fallbacks below the
    launch-args path, in order:

    1. /slots -> the first slot's n_ctx: the per-slot window a single
       request actually gets, the #1156 lesson read from the runtime.
       First because it outranks any pool-level number: a server that
       splits --ctx-size across --parallel slots reports the split here,
       so no division is ever applied to it and it never double-applies.
    2. meta.n_ctx on the /v1/models entry - the status-less shape carries
       it; no --parallel division applies (it is a runtime value).
    3. /props -> default_generation_settings.n_ctx, the router's
       per-request default.

    Any doubt -> None, never guess: a missing field falls through to the
    next source, and the learned-from-rejection cache stays the backstop."""
    now = time.monotonic()
    key = _cache_key(api_base, model)
    if key in _router_cache and now - _router_cached_at.get(key, 0) < _SHOW_TTL:
        return _router_cache[key]
    result: int | None = None
    meta_ctx: int | None = None
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            url = api_base.rstrip("/")
            if not url.endswith("/models"):
                url += "/models"
            r = await client.get(url, headers=headers)
            if r.status_code == 200:
                payload = r.json()
                # Shape-validate before field access (#579 review): a 200 with
                # a JSON array or {"data": [null]} must read as 'unknown', not
                # raise AttributeError past the except tuple.
                entries = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(entries, list):
                    for entry in entries:
                        if not isinstance(entry, dict) or entry.get("id") != model:
                            continue
                        status = entry.get("status")
                        if isinstance(status, dict):
                            result = _ctx_size_from_argv(status.get("args"))
                            if result is None:
                                result = _ctx_size_from_ini(status.get("preset"))
                            if result is not None:
                                # #1156: --ctx-size is the TOTAL pool; --parallel N
                                # splits it across N slots, so a single request runs
                                # n_ctx = ctx-size / N. Slot count: argv first, the
                                # preset body only when argv supplies NO applicable
                                # value (an explicit --parallel 1 must win over a
                                # preset), and 1 when neither has one - a server
                                # without the flag runs a single slot.
                                parallel = _parallel_from_argv(status.get("args"))
                                if parallel is None:
                                    parallel = _parallel_from_ini(status.get("preset"))
                                result = _per_slot_ctx(result, parallel or 1)
                        if result is None:
                            # #1307 fallback 2: the status-less shape carries the
                            # runtime n_ctx on meta (no division - it is not the
                            # --ctx-size pool). Held back while /slots gets its
                            # chance: the per-slot value outranks it (#1156).
                            meta = entry.get("meta")
                            if isinstance(meta, dict):
                                meta_ctx = _positive_int(meta.get("n_ctx"))
                        break
            if result is None:
                # #1307 fallback 1: the per-slot value a single request
                # actually gets. A non-router base answers 404/405 here and
                # reads as a miss, as before.
                result = _slots_n_ctx(await _get_json(client, _slots_url(api_base), headers))
            if result is None:
                result = meta_ctx
            if result is None:
                # #1307 fallback 3: the router's per-request default.
                result = _props_n_ctx(await _get_json(client, _props_url(api_base), headers))
    except (httpx.HTTPError, ValueError, TypeError):
        result = None
    _router_cache[key] = result
    _router_cached_at[key] = now
    if result:
        log.info(
            "context window for %s from router probe: %d (per-slot, #1156/#1307)",
            model,
            result,
        )
    return result


def _native_base(api_base: str) -> str:
    """The server root behind an OpenAI-style base (strip a trailing
    /v1[N]) - llama.cpp's server endpoints (/slots, /props) live at the
    root, not under /v1. Mirrors _from_ollama's split('/v1')[0] rule."""
    return api_base.split("/v1")[0]


def _slots_url(api_base: str) -> str:
    return _native_base(api_base).rstrip("/") + "/slots"


def _props_url(api_base: str) -> str:
    return _native_base(api_base).rstrip("/") + "/props"


def _positive_int(value) -> int | None:
    """A positive int out of a JSON value, or None. The never-guess
    contract: garbage, zero, and negative all read as 'unknown'."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


async def _get_json(client: httpx.AsyncClient, url: str, headers: dict):
    """GET a JSON body, or None on anything but a 200 with valid JSON
    (#1307: a router-less base answers 404/405 and must read as a miss,
    not raise past the caller's except tuple)."""
    try:
        r = await client.get(url, headers=headers)
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except (ValueError, TypeError):
        return None


def _slots_n_ctx(payload) -> int | None:
    """The per-slot n_ctx from a /slots payload (#1307): the window a
    single request actually gets, the #1156 lesson read from the runtime.
    The first slot with a positive n_ctx wins; a server that splits
    --ctx-size across --parallel slots reports the split here, so no
    pool-level division is ever applied to it.

    The router's /slots endpoint answers with a bare LIST of slot objects
    (the same shape slotcache._probe consumes from the same endpoint,
    #1336), so a list payload is iterated directly; the wrapped
    {"slots": [...]} dict shape is kept for tolerance."""
    if isinstance(payload, list):
        slots = payload
    elif isinstance(payload, dict):
        slots = payload.get("slots")
        if not isinstance(slots, list):
            return None
    else:
        return None
    for slot in slots:
        if isinstance(slot, dict):
            n = _positive_int(slot.get("n_ctx"))
            if n is not None:
                return n
    return None


def _props_n_ctx(payload) -> int | None:
    """The router's default per-request window from a /props payload
    (#1307, default_generation_settings.n_ctx). Last probe resort: it is
    server-level, not model-level, so it only runs when the catalog entry
    carried no window at all."""
    if not isinstance(payload, dict):
        return None
    dgs = payload.get("default_generation_settings")
    if not isinstance(dgs, dict):
        return None
    return _positive_int(dgs.get("n_ctx"))


def _cache_key(api_base: str, model: str) -> str:
    """Cache identity for the provider-routed probes: (endpoint, model).
    Two providers exposing the same bare model id with different windows
    must not share an entry (CodeRabbit round on PR #579; the same
    identity rule as the Ollama cache below)."""
    return f"{(api_base or '').rstrip('/')}|{model}"


def _ctx_size_from_ini(preset) -> int | None:
    """ctx-size out of a llama.cpp router preset body (ini-style lines,
    `ctx-size = 65535`; also accepts the key with dashes). Returns None
    when absent — never guess."""
    if not isinstance(preset, str):
        return None
    for line in preset.splitlines():
        s = line.strip()
        if "=" not in s:
            continue
        k, _, v = s.partition("=")
        k = k.strip().strip('"').strip("'").lower().lstrip("-")
        if k not in {"ctx-size", "ctx.size", "ctxsize"}:
            continue
        try:
            n = int(v.strip().strip('"').strip("'"))
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return None


def _parallel_from_argv(lines) -> int | None:
    """--parallel out of an argv list, or None when argv supplies no
    applicable value (flag absent, dangling, or invalid). None is distinct
    from an explicit --parallel 1: the preset body is consulted only on
    None, so a valid argv value always wins (#1157 review). Never zero or
    negative (a division by zero would crash the probe)."""
    if not lines:
        return None
    it = iter(lines)
    for a in it:
        s = str(a).strip()
        val = None
        if s == "--parallel":
            val = next(it, None)
        elif s.startswith("--parallel="):
            val = s.split("=", 1)[1]
        elif s.startswith("--parallel") and len(s) > len("--parallel"):
            val = s[len("--parallel"):]
        if val is None:
            continue
        try:
            n = int(str(val).strip().strip('"').strip("'"))
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return None


def _parallel_from_ini(preset) -> int | None:
    """parallel out of a llama.cpp router preset body (ini-style lines,
    `parallel = 2`), or None when absent — same 'no applicable value'
    contract as the argv parser."""
    if not isinstance(preset, str):
        return None
    for line in preset.splitlines():
        s = line.strip()
        if "=" not in s:
            continue
        k, _, v = s.partition("=")
        k = k.strip().strip('"').strip("'").lower().lstrip("-")
        if k != "parallel":
            continue
        try:
            n = int(v.strip().strip('"').strip("'"))
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return None


def _per_slot_ctx(ctx_size: int, parallel: int) -> int:
    """The window a single request actually gets: llama.cpp splits --ctx-size
    across --parallel slots, so each slot runs n_ctx = ctx_size / parallel
    (#1156). The compaction gate and the UI bar must use this, not the
    total pool: a 512k pool over 2 slots is a 256k request, and a trigger
    computed from the pool fires after the session is already dead.
    Floor-division, minimum 1 — a tiny pool over many slots still yields a
    positive (if useless) window, never zero or negative."""
    if ctx_size <= 0:
        return 0
    return max(1, ctx_size // max(1, parallel))


def _ctx_size_from_argv(lines) -> int | None:
    """--ctx-size out of an argv list or an ini-style preset body.
    Returns None when the flag is absent (never guess a default: a wrong
    window is worse than an unknown one)."""
    if not lines:
        return None
    it = iter(lines)
    for a in it:
        s = str(a).strip()
        val = None
        if s == "--ctx-size":
            val = next(it, None)
        elif s.startswith("--ctx-size="):
            val = s.split("=", 1)[1]
        elif s.startswith("--ctx-size") and len(s) > len("--ctx-size"):
            # llama.cpp single-dash-style glue (--ctx-size65535) is not a
            # real shape, but a bare "--ctx-size" with the value glued on
            # would otherwise read as None.
            val = s[len("--ctx-size"):]
        if val is None:
            continue
        try:
            n = int(str(val).strip().strip('"').strip("'"))
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return None


async def get_context_window(
    model: str | None,
    cfg: dict | None = None,
    api_base: str | None = None,
    api_key: str = "",
) -> int | None:
    """Resolve the context window for a model id (see module docstring)."""
    if not model:
        return None
    cfg = cfg or {}
    # Per-model Settings map first (model id -> {context_window}); the
    # legacy flat map is the fallback for pre-upgrade rows.
    mc = cfg.get("model_context") or {}
    override = (mc.get(model) or {}).get("context_window")
    if not override:
        override = (cfg.get("context_window_overrides") or {}).get(model)
    if override:
        try:
            return int(override)
        except (TypeError, ValueError):
            pass
    base = api_base or (cfg.get("api_base") or "")
    reported = await _from_ollama(base, api_key, model)
    if reported:
        return reported
    reported = await _from_llamacpp_router(base, api_key, model)
    if reported:
        return reported
    # #1191: the window the server taught us through a rejection - the
    # fallback for providers that report nothing through any probe. Last
    # in the resolution order: an explicit override and both probes win.
    learned = learned_context_window(base, model)
    if learned:
        return learned
    return _from_table(model)


def split_model_route(model: str, cfg: dict) -> tuple[str, str, str]:
    """Parse "provider::model" into (bare, base, key) for this provider's endpoint.

    Unknown providers degrade to the active provider's endpoint.
    """
    if "::" in model:
        provider, bare = model.split("::", 1)
        p = (cfg.get("providers") or {}).get(provider)
        if p:
            return bare, p.get("api_base") or "", p.get("api_key") or ""
    return model, cfg.get("api_base") or "", cfg.get("api_key") or ""
