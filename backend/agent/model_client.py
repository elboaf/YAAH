"""Model client: OpenAI-compatible chat completions with tool calling.

Works with OpenAI, OpenRouter, Ollama, LM Studio, or any compatible endpoint.
Supports both blocking and streaming responses.
"""
import asyncio
import json
import re
import logging
import time
from typing import AsyncIterator

import httpx

from backend.agent.config import load_config

# Diagnostics go to stderr → %TEMP%/yaah-backend.log (tee'd by the Tauri
# shell), so "model ignored the tools" vs "tools never sent" vs "server
# dropped them" is answerable from the log on any machine.
log = logging.getLogger("yaah.model")


class ModelError(Exception):
    pass


class ModelTimeout(ModelError):
    """The provider never responded within the timeout window (issue #43):
    rendered as "no response from <provider> after <n>s" instead of a raw
    httpx error string, so a hung call is distinguishable from any other
    API failure."""


class ModelCancelled(ModelError):
    """The in-flight provider call was cancelled by the user (Stop button,
    issue #389). Distinguished from a provider failure so the run loop can
    settle the turn as 'stopped' instead of surfacing an API error."""


class SpendCeilingExceeded(ModelError):
    """#1342: the run's spend dial refused the NEXT model call - the
    token counter is at or past the ceiling. Loop-local by design: the
    run parks 'budget exhausted' and never retries. Distinguished from
    every provider failure so the refusal can never be read as an API
    error, and from the access-mode denials so it never looks like one."""


class ModelImageRejected(ModelError):
    """The provider rejected the request because it cannot accept image
    input (issue #428). llama.cpp-class servers without a mmproj validate
    the request before prefill and reject the WHOLE call with
    "image input is not supported - hint: ... provide the mmproj"; the
    caller's auto-retry (Q23) is byte-identical, so it fails the same way
    and the turn dies before the model ever reads the store-rel annotation
    that would let it wire generate_image. Distinguished so the caller can
    strip the image parts (the text parts - with the #406 store-rel
    annotations - survive) and retry text-only."""


class ModelContextExceeded(ModelError):
    """The provider rejected the request for SIZE (issue #1191): the
    prompt is larger than the model's context window. The turn's pre-call
    check cannot cover every case by construction (a wrong estimate for
    one step, an unknown window, one tool result larger than the free
    space), so this error is the recovery trigger: the caller folds the
    history with the reactive trigger and retries the request.
    ``request_tokens`` and ``limit`` carry the numbers the provider
    reported (either None when it did not) - the limit is learned from
    them and feeds the next pre-call check."""

    def __init__(self, message: str, request_tokens: int | None = None,
                 limit: int | None = None):
        super().__init__(message)
        self.request_tokens = request_tokens
        self.limit = limit


# Context-overflow detection (issue #1191). One detector covers the known
# provider shapes so no provider adapter re-implements it (story 19): the
# structured body is read first, the message text second.
_CONTEXT_OVERFLOW_TEXT_MARKERS = (
    # llama.cpp: {"code":400,"message":"request (262197 tokens) exceeds
    #  the available context size (262144 tokens)...",
    #  "type":"exceed_context_size_error","n_prompt_tokens":...,"n_ctx":...}
    "exceed_context_size_error",
    "exceeds the available context size",
    "exceed context size",
    # OpenAI-compatible gateways
    "context_length_exceeded",
    "maximum context length",
    # Anthropic
    "prompt is too long",
)

# "N tokens" with optional comma separators (the owner's llama.cpp shape and
# the generic "maximum context length is 8192 tokens" shape both match).
_TOKENS_NUMBER_RE = re.compile(r"(\d[\d,]*)\s*tokens", re.I)
# "maximum context length is 8192 tokens" - the limit-only shape.
_MAX_CONTEXT_RE = re.compile(r"maximum context length\s*(?:is|of)?\s*(\d[\d,]*)", re.I)
# The OpenAI/llama.cpp body shape error codes that mean overflow.
_OVERFLOW_ERROR_CODES = ("context_length_exceeded", "exceed_context_size_error")
# Anthropic: "prompt is too long: 250000 tokens > 200000 maximum".
_PROMPT_TOO_LONG_RE = re.compile(
    r"prompt is too long:?\s*(\d[\d,]*)\s*tokens\s*>\s*(\d[\d,]*)", re.I)


def _parse_int_maybe(text) -> int | None:
    try:
        return int(str(text).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def classify_context_overflow(status: int, body: str) -> dict | None:
    """Detect a context-overflow rejection in an error response.

    Returns ``{"request_tokens": int | None, "limit": int | None}`` when
    the response is a context-overflow rejection, else None. Reads the
    structured body first (llama.cpp's ``n_prompt_tokens``/``n_ctx``, the
    OpenAI ``error.code`` shape), then the message text (the Anthropic
    "prompt is too long" shape, the generic "maximum context length is N
    tokens" shape). Negative controls stay negative: a 400 for a bad tool
    call, a 500 server error, an image rejection, and a rate limit carry
    none of these markers and return None.
    """
    if status == 200:
        return None
    body = body or ""
    low = body.lower()
    # Structured body first.
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        # llama.cpp: the numbers are top-level.
        n_prompt = _parse_int_maybe(data.get("n_prompt_tokens"))
        n_ctx = _parse_int_maybe(data.get("n_ctx"))
        if n_prompt is not None and n_ctx is not None:
            return {"request_tokens": n_prompt, "limit": n_ctx}
        err = data.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("type") or "").lower()
            if code in _OVERFLOW_ERROR_CODES:
                got = {
                    "request_tokens": _parse_int_maybe(err.get("n_prompt_tokens")),
                    "limit": _parse_int_maybe(err.get("n_ctx")),
                }
                if got["limit"] is None:
                    got.update(_numbers_from_text(str(err.get("message") or "")))
                return got
        if str(data.get("type") or "").lower() in _OVERFLOW_ERROR_CODES:
            got = {
                "request_tokens": _parse_int_maybe(data.get("n_prompt_tokens")),
                "limit": _parse_int_maybe(data.get("n_ctx")),
            }
            if got["limit"] is None:
                got.update(_numbers_from_text(str(data.get("message") or "")))
            return got
    # Message text second. #1207 review: an error CODE embedded in the
    # message text ("not_context_length_exceeded", a tool name carrying
    # the marker) must not classify an unrelated error as overflow. The
    # code markers are matched as delimited tokens (word boundaries /
    # quotes), the phrase markers as plain substrings - one set, two
    # rules, so a phrase inside a longer word still counts.
    code_hits = any(
        re.search(rf"(?<![a-z0-9_]){re.escape(code)}(?![a-z0-9_])", low)
        for code in _OVERFLOW_ERROR_CODES
    )
    phrase_hits = any(
        marker in low
        for marker in _CONTEXT_OVERFLOW_TEXT_MARKERS
        if marker not in _OVERFLOW_ERROR_CODES
    )
    if not (code_hits or phrase_hits):
        return None
    return _numbers_from_text(body)


def _numbers_from_text(text: str) -> dict:
    """The (request_tokens, limit) pair from an overflow message text.

    llama.cpp shape: "request (262197 tokens) exceeds the available
    context size (262144 tokens)" - the first number is the request, the
    second the limit. OpenAI shape: "maximum context length is 8192
    tokens". Anthropic shape: "prompt is too long: 250000 tokens >
    200000 maximum". Numbers may carry comma separators (story: the
    number-parsing tests)."""
    low = (text or "").lower()
    numbers = _TOKENS_NUMBER_RE.findall(text or "")
    if "exceeds the available context size" in low and len(numbers) >= 2:
        return {"request_tokens": _parse_int_maybe(numbers[0]),
                "limit": _parse_int_maybe(numbers[1])}
    m = _MAX_CONTEXT_RE.search(text or "")
    if m:
        return {"request_tokens": None, "limit": _parse_int_maybe(m.group(1))}
    m = _PROMPT_TOO_LONG_RE.search(text or "")
    if m:
        return {"request_tokens": _parse_int_maybe(m.group(1)),
                "limit": _parse_int_maybe(m.group(2))}
    return {"request_tokens": None, "limit": None}


def _raise_or_plain_model_error(status: int, body: str) -> None:
    """Classify a non-200 response and raise the matching typed error.

    Issue #428 (image rejection) and issue #1191 (context overflow) are
    checked in order: an image rejection is a request-shape problem the
    text-only retry answers, never a size problem. Anything else raises a
    plain ModelError - an overflow error must never be mistaken for a real
    bad request (story 10)."""
    if _looks_like_image_rejection(status, body):
        raise ModelImageRejected(f"Model API error {status}: {body[:500]}")
    overflow = classify_context_overflow(status, body)
    if overflow is not None:
        raise ModelContextExceeded(
            f"Model API error {status}: {body[:500]}",
            request_tokens=overflow["request_tokens"],
            limit=overflow["limit"],
        )
    raise ModelError(f"Model API error {status}: {body[:500]}")


# Image-input rejection markers (issue #428). Matched against the raw error
# body, case-insensitively: llama.cpp "image input is not supported - hint:
# ... provide the mmproj", Ollama "not support image", LM Studio variants.
IMAGE_REJECT_MARKERS = (
    "image input is not supported",
    "provide the mmproj",
    "mmproj",
    "not support image",
    "does not support images",
    "image is not supported",
    "unsupported image",
    "vision is not supported",
    "vision not supported",
    "not a multimodal",
    "no multimodal",
)


def _looks_like_image_rejection(status: int, body: str) -> bool:
    """Heuristic over the error body: a non-200 whose text matches an
    image/vision/mmproj rejection marker. Deliberately loose - a false
    positive costs one text-only retry of an already-failing call; a false
    negative re-creates the dead turn."""
    if status == 200:
        return False
    low = (body or "").lower()
    return any(marker in low for marker in IMAGE_REJECT_MARKERS)


# The note a non-vision context carries (issue #428). Exported so the
# reactive retry and the #430 proactive pre-strip say the SAME thing to the
# model through the SAME helper - one wording to maintain.
IMAGE_REJECTION_NOTE = (
    "The user attached image(s), but the current model "
    "provider rejected image input, so the image bytes "
    "were removed from this context. The store rel path "
    "annotations under the attached images remain valid: "
    "pass those paths to generate_image (mode \"edit\", "
    "reference_images) or upscale_image (path) - they resolve the stored "
    "files server-side without vision."
)

# Generic wording for the #430 proactive path (the provider did not reject
# anything - it merely reports no vision).
IMAGE_NOVISION_NOTE = (
    "The current model provider reports no vision support, so the image "
    "bytes were left out of this context. The store rel path annotations "
    "under the attached images remain valid: pass those paths to "
    "generate_image (mode \"edit\", reference_images) or "
    "upscale_image (path) - they resolve the stored files "
    "server-side without vision."
)


def merge_note_into_first_system(messages: list, note: str) -> None:
    """Fold `note` into the FIRST system message in place - never a second
    system row: strict chat templates (llama.cpp qwen-class) reject any
    system message after the first (#428 contract, asserted by the #428
    e2e test). Transient by design: the frozen head on the conversation row
    replays unchanged next turn (KV-cache stability, #375). Mutates the
    first message's content string; inserts a system row only when the
    context has none at all."""
    idx = next(
        (i for i, m in enumerate(messages) if m.get("role") == "system"),
        None,
    )
    if idx is None:
        messages.insert(0, {"role": "system", "content": note})
        return
    head = messages[idx]
    content = head.get("content")
    if isinstance(content, list):
        # Parts-list head (rare: a system row built as a parts list):
        # collapse to its text parts rather than str()-ing the structure.
        texts = [
            str(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        content = "\n".join(texts)
    head["content"] = (content or "") + "\n\n" + note


def has_image_parts(messages: list) -> bool:
    """True when any message carries an image_url part (parts-list content).
    Cheap scan for the #430 turn seam - don't probe providers that have
    nothing to strip."""
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url"
            for p in content
        ):
            return True
    return False


def strip_image_parts(messages: list) -> tuple[list, int]:
    """Return (copy_of_messages_without_image_url_parts, count_stripped).

    Deep-copies each message dict and keeps ONLY the text parts of parts-list
    contents (the text parts carry the #406 store-rel annotations a
    non-vision model still needs to wire generate_image/upscale_image).
    String contents and tool_calls/tool/assistant/system rows pass through
    untouched. Pure function so the strip rules are unit-testable.
    """
    out: list = []
    stripped = 0
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list):
            texts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    stripped += 1
                    continue
                if isinstance(part, dict) and part.get("type") == "text":
                    texts.append(str(part.get("text") or ""))
                    continue
                if isinstance(part, dict):
                    texts.append(json.dumps(part))
                else:
                    texts.append(str(part))
            new_m = dict(m)
            new_m["content"] = "\n".join(texts)
            out.append(new_m)
        else:
            out.append(dict(m) if isinstance(m, dict) else m)
    return out, stripped


def strip_image_parts_live(*groups: list) -> tuple[tuple[list, ...], int]:
    """#1208 review: strip each group in place, PRESERVING dict identity.

    ``strip_image_parts`` copies EVERY dict with list content - even a
    text-only one whose content it re-serializes. For the mid-turn
    rebuild that identity break is a bug: the loop's live-only registry
    and tail captures match messages by ``id()``, so a copied dict no
    longer matches and the next rebuild drops the message's content
    (queued-skill instructions lost). Here a dict is copied ONLY when it
    actually loses image parts; unchanged dicts are passed through as
    the same objects. Pure function. Returns ``((stripped_groups...),
    total_images_stripped)`` so a caller stripping one list gets the
    stripped list and the count in one call.
    """
    out_groups: list[list] = []
    stripped_total = 0
    for group in groups:
        new_group: list = []
        for m in group:
            content = m.get("content") if isinstance(m, dict) else None
            if isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url"
                for p in content
            ):
                stripped_m, n = strip_image_parts([m])
                stripped_total += n
                new_group.append(stripped_m[0])
            else:
                new_group.append(m)
        out_groups.append(new_group)
    return tuple(out_groups), stripped_total


# llama.cpp (and friends) send zero response bytes until prompt prefill
# finishes, so the httpx READ timeout must cover the whole prefill, not the
# inter-chunk gap: at ~40 tok/s a 128k-token cold prefill runs ~55 minutes.
# A short read timeout doesn't just fail the request — when the caller
# retries, the server gets a new prompt mid-prefill and never converges.
# 3600 s reads are still bounded so a dead socket eventually surfaces;
# connect/write/pool stay tight.
# #799: the ninfer engine resolves omitted sampling fields to the
# model-registered defaults, and its answer (post-thinking) phase then
# inherits the thinking-phase sampler (temp 1.0 on the resident Qwen3.5
# artifact) unless the request carries post_thinking. The cooled default
# ships IN CODE so every machine gets it, not just machines whose local
# config.json carries the #799 snippet. A provider block's explicit value
# still wins; an explicit JSON null turns the default off.
NINFER_DEFAULT_POST_THINKING = {"temperature": 1.0}

CHAT_CONNECT_TIMEOUT = 10
CHAT_READ_TIMEOUT = 3600
CHAT_WRITE_TIMEOUT = 60
CHAT_POOL_TIMEOUT = 10


def _chat_timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=CHAT_CONNECT_TIMEOUT,
        read=CHAT_READ_TIMEOUT,
        write=CHAT_WRITE_TIMEOUT,
        pool=CHAT_POOL_TIMEOUT,
    )


# Issue #1087: one pooled client per event loop, shared by every chat()
# call (blocking and streaming) and the aux calls around a turn (gate
# probes, title, verifier, extraction).
# Per-call AsyncClient construction paid a fresh TCP connect (plus TLS
# handshake for remote providers) on EVERY call to the same api_base - and
# httpx pools connections only WITHIN a client instance, so the pool only
# helps if the SAME client is returned every time.
#
# Issue #1186: "the same client" must mean per EVENT LOOP, not per
# process. The LAN listener runs a second uvicorn server on its own loop
# in its own thread (lan_host._LanServer), and remote turns / plain API
# routes execute model calls on whichever loop the request arrived on.
# anyio's asyncio backend keeps a read_event (an asyncio.Event) per pooled
# connection, bound to the loop that opened it - when a client built on
# loop A later serves a request from loop B and httpcore hands it A's
# pooled connection, read_event.wait() raises "bound to a different event
# loop" and the turn dies. One client per loop pools and reuses only that
# loop's connections; the cross-loop reuse that poisons anyio disappears.
#
# Each client is created lazily on first use within its loop. The factory
# indirection exists so tests can pin a MockTransport while the pooling
# stays real: they patch httpx.AsyncClient on this module's namespace and
# every construction goes through _new_client(). Shutdown handling is not
# needed: the clients live for the process, and the map is bounded by the
# number of event loops (primary, LAN, and anything future).
# Keys: id(loop) for the default (verified) profile, (id(loop), True) for
# a loop's insecure profile (#1247). Bounded by loops x trust profiles.
_shared_clients: dict = {}


def retire_loop_client(loop: asyncio.AbstractEventLoop) -> None:
    """Close and drop that loop's shared client ON THAT LOOP, before the
    loop closes. Call from the serving loop's own thread while the loop
    can still run tasks (the LAN listener's _serve teardown is the only
    loop with a finite lifetime today). Without this, a disable/re-enable
    of LAN hosting leaves the dead loop's client in the map forever: its
    keep-alive sockets are never closed, and a re-enable builds a second
    client on the replacement loop. A live loop's client is never
    touched - reuse continues for as long as the loop runs.

    The close MUST run on the serving loop: a helper loop in the same
    thread cannot run while the serving loop is running, and the serving
    loop is already closed by the time a thread-level teardown could
    observe it - the serving loop itself is the only place the client's
    bound resources can be released cleanly.

    #1247: retires BOTH trust profiles for the loop (the default and an
    insecure one), one run_until_complete for both closes."""
    entries = [(k, _shared_clients.pop(k, None)) for k in (id(loop), (id(loop), True))]
    closers = []
    for _key, client in entries:
        if client is None:
            continue
        aclose = getattr(client, "aclose", None)
        if aclose is not None:
            closers.append(aclose)
    if not closers:
        return

    async def _close_all() -> None:
        # CodeRabbit #1255 round 1: attempt EVERY close independently -
        # one profile's aclose() failure must not skip the other's, or a
        # dropped map entry leaves its sockets unclosable by any later
        # retirement.
        for aclose in closers:
            try:
                await aclose()
            except Exception as e:  # noqa: BLE001 - teardown must not raise
                log.warning("retiring loop client failed: %s", e)

    loop.run_until_complete(_close_all())


def _new_client(insecure: bool = False) -> httpx.AsyncClient:
    """The shared, pooled client for the RUNNING event loop (#1087,
    per-loop since #1186). Lazily created on first use within the loop;
    httpx pools connections WITHIN a client instance, so reuse requires
    returning the SAME object every time - not a fresh one per call -
    but the object must be scoped to the loop that opened the pooled
    connections, or anyio's read-events cross loops and explode.

    #1247: ``insecure`` is the per-provider TLS opt-in (allow self-signed).
    The pool is keyed by (loop, trust profile): httpx verifies at client
    construction, so one client per trust profile is the only way a
    self-signed provider can coexist with verifying ones on the same loop.
    The default profile (verified) keeps the legacy int key, so a plain
    ``_new_client()`` still finds/creates the one client per loop that
    #1087/#1186/#1187 pool."""
    loop = asyncio.get_running_loop()
    key = id(loop) if not insecure else (id(loop), True)
    client = _shared_clients.get(key)
    if client is None:
        client = httpx.AsyncClient(
            timeout=_chat_timeout(), verify=not insecure
        )
        _shared_clients[key] = client
    return client


def reset_shared_client() -> None:
    """Drop the shared clients for ALL loops so the next _new_client()
    builds fresh ones. Test seam: a test that patched httpx.AsyncClient on
    this module (to pin a MockTransport) must not inherit a client built
    before its patch, and must not leak one built under the patch to later
    tests."""
    _shared_clients.clear()



def _provider_from_base(api_base: str) -> str:
    """A short provider label for UI readouts, derived from the API base."""
    try:
        host = api_base.split("//", 1)[-1].split("/", 1)[0].lower()
    except (AttributeError, IndexError):
        return api_base or "provider"
    if "openrouter" in host:
        return "openrouter"
    if "openai" in host:
        return "openai"
    if "anthropic" in host:
        return "anthropic"
    if "ollama" in host or "localhost" in host or "127.0.0.1" in host:
        return "local"
    return host or "provider"


def _classify_timeout(e: Exception, provider: str, started: float) -> ModelTimeout:
    elapsed = int(time.monotonic() - started)
    return ModelTimeout(
        f"no response from {provider} after {elapsed}s "
        f"(timeout) — the provider may be hung, offline, or unreachable"
    )


def _build_payload(
    cfg: dict, tools: list | None, stream: bool, max_tokens: int | None = None
) -> dict:
    """The chat-completions request body. Pure so the param-gating rules are
    unit-testable without HTTP.

    Generation knobs stay with the provider unless a provider block opts in:
    temperature/post_thinking ride when the RESOLVED call's provider block
    sets them (issue #799 — ninfer resolves omitted fields to the
    model-registered sampler, and its answer phase otherwise inherits the
    thinking-phase one). Ninfer blocks additionally get the shipped cooled
    default (NINFER_DEFAULT_POST_THINKING) so the fix rides the build to
    every machine; explicit block values win, explicit null opts out.
    Everything else keeps the documented no-send behavior and max_tokens
    rides only when a caller explicitly caps the call (slotcache aux prefill).
    """
    payload = {
        "model": cfg["model"],
        "messages": [],
        "stream": stream,
    }
    # #799: knobs come from the resolved call's provider block, so a
    # per-chat provider::model override applies that provider's values.
    # Top-level config stays ignored (#411). Ninfer blocks additionally
    # get the shipped cooled default unless the block sets post_thinking
    # itself (dict = verbatim override; explicit null = off) — the
    # default exists so the sampler fix rides the build to every
    # machine, not only ones with a hand-edited config.json.
    block = (cfg.get("providers") or {}).get(cfg.get("active_provider") or "")
    if block:
        if block.get("temperature") is not None:
            payload["temperature"] = block["temperature"]
        pt = block.get("post_thinking")
        if isinstance(pt, dict):
            payload["post_thinking"] = dict(pt)
        elif (
            "post_thinking" not in block  # explicit null = off (get() can't tell)
            and "ninfer" in (cfg.get("active_provider") or "")
        ):
            payload["post_thinking"] = dict(NINFER_DEFAULT_POST_THINKING)
    # Reasoning effort is set per chat (or inherited from the new-chat
    # default in the sidebar); blank means use the provider default.
    effort = (cfg.get("reasoning_effort") or "").strip().lower()
    if effort and len(effort) <= 64:
        payload["reasoning_effort"] = effort
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if stream:
        # Ask for exact usage (usage.prompt_tokens = what this call actually
        # fed the model) even in streaming mode. OpenAI-compatible servers
        # that don't know the option just ignore it.
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
    return payload


def _resolve_call_cfg(cfg: dict, model: str = "", effort: str | None = "") -> dict:
    """Apply per-call model/effort overrides to a config copy. Pure so the
    precedence rules are unit-testable without HTTP.

    model: "" = the active global model; a bare id swaps the model name and
    keeps the active provider (back-compat branch — storage must never
    write this shape, see config.qualify_model_scope/#132);
    "provider::model" routes the call at that configured provider (base +
    key + model all swap, and the copy's active_provider is resolved to the
    targeted provider so consumers like the model_call event report the
    truth, not the ambient default).

    effort: "" = inherit the global reasoning_effort setting; None = THIS
    call explicitly sends no reasoning_effort param (#51/#76 — a chat whose
    stamped effort is '' chose Default deliberately; blank must not drag
    the global back in); any non-empty provider-advertised value overrides.
    """
    cfg = dict(cfg)
    if model:
        provider_name, sep, model_id = model.partition("::")
        if sep:
            prov = (cfg.get("providers") or {}).get(provider_name)
            if not prov:
                raise ModelError(
                    f"Unknown provider '{provider_name}' in model override "
                    f"'{model}'. Check Settings → Providers.")
            cfg["api_base"] = prov.get("api_base") or ""
            cfg["api_key"] = prov.get("api_key") or ""
            cfg["model"] = model_id
            # #132: report the RESOLVED routing, not the ambient default —
            # the model_call event ("waiting for <provider>") and any other
            # consumer must name the provider this call actually targets.
            cfg["active_provider"] = provider_name
        else:
            # Bare ids stay the back-compat branch: the model swaps, the
            # ambient provider does too. Storage must never write this
            # shape (see qualify_model_scope) — a bare scope has no routing
            # provider and drifts with the sidebar default.
            cfg["model"] = model
    if effort is None:
        cfg["reasoning_effort"] = ""
    elif effort:
        cfg["reasoning_effort"] = effort.strip().lower()
    return cfg


async def chat(
    messages: list,
    tools: list | None = None,
    stream: bool = False,
    model: str = "",
    effort: str | None = "",
    max_tokens: int | None = None,
) -> dict | AsyncIterator[dict]:
    """Call the model. Returns full response dict, or async iterator of
    streaming deltas if stream=True.

    model/effort: per-call overrides for scheduled agents (issue #41) and,
    since #51/#76, for per-chat scoping — see _resolve_call_cfg for the
    precedence (effort None = the reasoning_effort param is explicitly NOT
    sent this call, regardless of the global setting).
    max_tokens: opt-in generation cap (slotcache's aux prefill, #557);
    left unset for normal calls, whose provider defaults apply."""
    cfg = _resolve_call_cfg(dict(load_config()), model, effort)
    if not cfg["providers"]:
        raise ModelError(
            "No model provider configured. Open Settings and add a provider "
            "(API base, key, model) to start chatting.")
    if not cfg["api_key"] and "openai.com" in cfg["api_base"]:
        raise ModelError("No API key configured. Set AGENT_API_KEY or edit data/config.json")

    payload = _build_payload(cfg, tools, stream, max_tokens=max_tokens)
    payload["messages"] = messages
    log.info("model call: base=%s model=%s tools_sent=%d stream=%s",
             cfg["api_base"], cfg["model"], len(tools or []), stream)

    headers = {"Authorization": f"Bearer {cfg['api_key']}"} if cfg["api_key"] else {}

    if not stream:
        started = time.monotonic()
        try:
            # #1087: shared pooled client - no context-manager close,
            # the client lives for the process (keep-alive pooling).
            # #1247: the per-provider self-signed opt-in selects the
            # loop's insecure pool profile (verify off at construction).
            client = _new_client(insecure=_insecure_provider(cfg, cfg["api_base"]))
            r = await client.post(
                f"{cfg['api_base'].rstrip('/')}/chat/completions",
                json=payload,
                headers=headers,
            )
        except httpx.TimeoutException as e:
            raise _classify_timeout(
                e,
                cfg.get("active_provider") or _provider_from_base(cfg["api_base"]),
                started,
            ) from e
        except httpx.ConnectError as e:
            raise _classify_connect_error(e, cfg) from e
        if r.status_code != 200:
            # #1208 review: classify the FULL body - the 500-char cut
            # belongs to the DISPLAYED message only. A provider error
            # with a long diagnostic field before the overflow code /
            # phrase produced an invalid JSON cut and a marker-less
            # text check, so an overflow raised as plain ModelError and
            # the loop burned a byte-identical retry on the same
            # oversized prompt.
            _raise_or_plain_model_error(r.status_code, r.text)
        data = r.json()
        log.info("model reply: finish=%s tool_calls=%d",
                 (data.get("choices") or [{}])[0].get("finish_reason"),
                 len((data.get("choices") or [{}])[0].get("message", {}).get("tool_calls") or []))
        return data

    # The payload already carries the per-call model/effort overrides; the
    # resolved api_base rides along explicitly so a provider::model override
    # targets the right host (the old re-read would have hit the active one).
    return _stream_response(
        payload, headers, cfg["api_base"],
        provider=cfg.get("active_provider"), model=cfg["model"],
        insecure=_insecure_provider(cfg, cfg["api_base"]),
    )


def _insecure_provider(cfg: dict, api_base: str | None = None) -> bool:
    """#1247: does the RESOLVED call's provider block opt into self-signed
    TLS? Read off the resolved provider block (active_provider names the
    targeted provider after a provider::model override), so a per-chat
    override carries that provider's own trust setting.

    #1256: the opt-in is also endpoint-bound - it applies ONLY when the
    endpoint this call actually targets matches the api_base the waiver
    was approved for (self_signed_api_base). api_base is the call's
    resolved endpoint (defaults to the config's derived top-level value);
    an AGENT_API_BASE override pointing at a different endpoint never
    inherits the grant. A grant WITHOUT a binding record (a hand-edited
    config, or a block built by a test/caller that predates the binding)
    fails closed: no record means the endpoint was never approved."""
    block = (cfg.get("providers") or {}).get(cfg.get("active_provider") or "")
    if not (block and block.get("allow_self_signed") is True):
        return False
    endpoint = api_base if api_base is not None else cfg.get("api_base")
    return block.get("self_signed_api_base") == endpoint


def _classify_connect_error(e: httpx.ConnectError, cfg: dict) -> ModelError:
    """#1247: a TLS verification failure reads as an opaque connect error
    today. Name it: cert problems (self-signed, expired, unknown CA) get an
    actionable message that points at the provider's trust setting."""
    text = str(e)
    provider = cfg.get("active_provider") or _provider_from_base(cfg.get("api_base") or "")
    if "certificate" in text.lower():
        return ModelError(
            f"TLS certificate verification failed for {provider} ({text}) - "
            f"if this endpoint uses a self-signed certificate, open Settings "
            f"-> Providers and enable \"allow self-signed certificate\" for "
            f"that provider"
        )
    return ModelError(
        f"cannot connect to {provider}: {text} - is the server up and the "
        f"API base URL correct?"
    )


def _stream_response(
    payload: dict,
    headers: dict,
    api_base: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    insecure: bool = False,
) -> "CancellableStream":
    """Closable async iterator of parsed SSE chunks: content deltas,
    tool_call deltas, and a final assembled message. api_base None = resolve
    from the live config (legacy direct callers). Opens with a model_call
    event (issue #43) so the UI can show "waiting for <provider>" between
    send and first token.

    provider/model: the RESOLVED call scope (per-chat override applied,
    #51/#76). The event must report what this call actually targets —
    re-reading the global config here made the waiting readout follow the
    sidebar default instead of the chat's pinned model.

    Issue #389: the iterator carries aclose() so a Stop can tear down the
    HTTP stream without draining it — the httpx client/stream `async with`
    exits only run when the generator body unwinds."""
    gen = _stream_gen(payload, headers, api_base, provider, model, insecure)
    return CancellableStream(gen)


class CancellableStream:
    """Async iterator delegating to an inner generator, with an explicit
    aclose() (issue #389): Stop must be able to release the provider
    connection immediately instead of waiting for the stream (or a GC
    finalizer) to end it."""

    def __init__(self, gen):
        self._gen = gen

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._gen.__anext__()

    async def aclose(self):
        await self._gen.aclose()


async def _stream_gen(
    payload: dict,
    headers: dict,
    api_base: str | None,
    provider: str | None,
    model: str | None,
    insecure: bool = False,
):
    if api_base is None:
        api_base = load_config()["api_base"]
    if provider is None or model is None:
        cfg = load_config()
        provider = provider if provider is not None else (
            cfg.get("active_provider") or _provider_from_base(api_base)
        )
        model = model if model is not None else cfg["model"]
    yield {"type": "model_call", "provider": provider, "model": model}
    started = time.monotonic()
    tool_calls: dict[int, dict] = {}
    finish_reason = None
    usage: dict | None = None
    n_content_chars = 0
    saw_done = False
    try:
        # #1087: shared pooled client (no per-call connect/TLS setup).
        # The stream context closes the RESPONSE, not the client — the
        # connection returns to the pool for the next call. #1247: the
        # per-provider trust profile picks the pool.
        async with _new_client(insecure=insecure).stream(
            "POST",
            f"{api_base.rstrip('/')}/chat/completions",
            json=payload,
            headers=headers,
        ) as r:
            if r.status_code != 200:
                body = (await r.aread()).decode("utf-8", errors="replace")
                # Issue #428 / #1191: same classification as the
                # non-streaming path - one detector, both call paths.
                # #1208 review: full body for classification (see the
                # non-streaming site); the cut is display-only.
                _raise_or_plain_model_error(r.status_code, body)

            async for line in r.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data.strip() == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                # OpenAI (with stream_options.include_usage) sends a final
                # choices-less chunk carrying usage; Ollama puts usage on the
                # last chunk alongside finish_reason. Capture either.
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                if delta.get("content"):
                    n_content_chars += len(delta["content"])
                    yield {"type": "content", "text": delta["content"]}

                # Reasoning models (GLM, DeepSeek-R1, ...) stream their
                # thinking as reasoning_content/reasoning deltas. Not kept
                # for the transcript \u2014 the UI telemetry tape consumes them.
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning and isinstance(reasoning, str):
                    yield {"type": "thinking", "text": reasoning}

                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls.setdefault(
                        idx,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]

                finish = choices[0].get("finish_reason")
                if finish:
                    finish_reason = finish
                    yield {"type": "finish", "reason": finish}
    except httpx.TimeoutException as e:
        # Issue #43: a provider that never answers (hung, offline,
        # unreachable) classified as its own failure mode instead of
        # a raw httpx error string.
        raise _classify_timeout(e, provider, started) from e
    except httpx.ConnectError as e:
        # #1247: same actionable classification as the non-streaming path.
        raise _classify_connect_error(
            e, {"active_provider": provider, "api_base": api_base}
        ) from e

    log.info(
        "model reply: finish=%s content_chars=%d tool_calls=%d prompt_tokens=%s (%s)",
        finish_reason, n_content_chars, len(tool_calls),
        (usage or {}).get("prompt_tokens"),
        ", ".join(t["function"]["name"] for t in tool_calls.values()) or "-",
    )
    if not saw_done and finish_reason is None:
        # The connection closed before the model finished (no [DONE],
        # no finish_reason). Treating this as a completed answer used
        # to end the turn silently with whatever partial content
        # arrived; surface it as a retryable error instead.
        raise ModelError(
            "model stream ended without a finish reason \u2014 the "
            "connection was likely dropped mid-response"
        )
    if usage and usage.get("prompt_tokens") is not None:
        yield {"type": "usage", "usage": usage}
    if tool_calls:
        # A provider glitch (or a hung stream that emitted only the slot
        # initializer) can leave a call with an empty id or name. Persisting
        # or replaying it poisons the history \u2014 every later turn then fails
        # with "tool messages must include a non-empty string tool_call_id".
        # Drop degenerate slots; an emission that becomes empty becomes a
        # normal no-tool-call reply.
        live = [
            tool_calls[i]
            for i in sorted(tool_calls)
            if tool_calls[i].get("id") and tool_calls[i].get("function", {}).get("name")
        ]
        if live:
            yield {"type": "tool_calls", "tool_calls": live}
