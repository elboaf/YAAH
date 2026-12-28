"""Configuration: model provider settings.

Multi-provider config: ``config.json`` holds a ``providers`` map
(name -> {api_base, api_key, model}) plus the ``active_provider`` whose
entry the agent chats through. Switching providers happens purely by
selecting a model from a provider's group in the sidebar dropdown.

Legacy flat configs (single api_base/api_key/model) are migrated on load.
Environment variables (AGENT_API_BASE/KEY/MODEL) override the active
provider's fields.
"""

import json
import logging
import os
import sys
from pathlib import Path


def _default_config_dir() -> Path:
    """Mirrors database._default_data_dir: the packaged app is a PyInstaller
    --onefile bundle, so __file__ points into a throwaway temp extraction
    that vanishes on exit — config written there never persisted."""
    if getattr(sys, "frozen", False):
        home = Path.home() / ".yaah"
        home.mkdir(parents=True, exist_ok=True)
        return home
    return Path(__file__).parent.parent / "data"


# YAAH_CONFIG_PATH lets the test suite redirect this (default path is the
# user's real config).
CONFIG_PATH = Path(
    os.environ.get("YAAH_CONFIG_PATH") or _default_config_dir() / "config.json"
)

DEFAULTS = {
    # New-chat reasoning effort is selected from the sidebar, not Settings.
    "reasoning_effort": "",
    # Agent loop tool-call rounds per turn (Settings -> General -> Max steps).
    # Pre-PR verification: run deterministic checks before push/PR.
    # No check list here — check selection is marker-gated per workspace
    # in prepr.default_checks (a Python repo must not run npm eslint).
    # Global/user config may still set explicit `checks` to override.
    "pre_pr": {
        "enabled": True,
    },
    # Agent loop tool-call rounds per turn (Settings → General → Max steps).
    "max_steps": 200,
    # Per-model step budgets (Settings -> Providers -> each model entry).
    # The agent loop resolves model entry > provider entry > max_steps.
    "model_steps": {},
    # #844: post-turn completion verifier. When True, a turn that stops
    # calling tools runs a cheap, tool-less verifier that audits the durable
    # objective against real evidence before the turn is allowed to finish;
    # on failure it loops with the verifier's nextAction (never trusts the
    # model's own stop). True = the ycode parity default; a flaky provider
    # fails OPEN (the turn still completes) rather than wedging.
    "completion_verifier": True,
    # #1225 phase 1: silent tool-call loop detector, watch-only (dry run).
    # Counts degenerate repetition events per model into app_meta
    # (loop_guard_meter); enforcement tiers are #1226, gated on a week
    # of this meter's firing data. Per-model overrides via
    # "model_loop_guard": {"ollama::Model": {...}} (model > global).
    # Ops: sqlite ~/.yaah/agent.db "select value from app_meta where
    # key='loop_guard_meter'".
    "loop_guard": {
        "enabled": True,
        "narrate_after": 2,
        "silent_narrate_after": 25,
        "repair_allowance": 2,
        # #1226: "narrate" (default) = force-narration nudges only;
        # "full" adds call denial and the turn stop. Full is opt-in
        # per model until the meter calibrates the thresholds.
        "level": "narrate",
        "deny_after": 3,
        "stop_after": 8,
        "disabled_providers": [],
    },
    "model_loop_guard": {},
    # Last workspace chosen in the sidebar, so it survives app restarts.
    "last_workspace": "",
    # Interface scale for the whole UI (CSS zoom on the app root). The
    # terminal-grade type ramp stays the 1.0 default; this is the user's
    # personal readability range (100/110/125/150%).
    "ui_scale": 1.0,
    # Voice dictation: local whisper.cpp by default; cloud = BYOK
    # OpenAI-compatible /audio/transcriptions endpoint.
    "voice": {
        "engine": "local",
        "cloud_endpoint": "",
        "cloud_api_key": "",
        "cloud_model": "whisper-1",
        # System-wide push-to-talk hotkey (hold = record, release = send).
        # "" disables. Tauri accelerator syntax, e.g. "Ctrl+Space".
        "ptt_hotkey": "Ctrl+Space",
        # #207: spoken-briefing (<say>) GENERATION toggle. False omits the
        # briefing section from the system prompt (the token saving IS the
        # feature) and suppresses the `say` stream event entirely — a
        # deliberate, opt-in hole in #66's never-silent guarantee. Playback
        # (tts_enabled) stays orthogonal: this is about generation.
        "say_emissions": True,
        # #207: render the captured briefing on its assistant message in
        # the chat tape (a reading aid; briefings are live-stream only —
        # they are stripped server-side before persistence).
        "say_in_chat": False,
        # #295: narrator persona for the spoken <say> briefings. Prompt
        # text only — the TTS voice (tts_voice) is orthogonal. Fixed v1
        # enum neutral|jester|elitest; absent/unset/unknown reads neutral
        # (say_emissions precedent, no migration). Chat emissions are
        # never colored by it; the boundary is written into each persona
        # block (see loop.SAY_PERSONAS).
        "say_persona": "neutral",
        # Read-aloud narration engine (#205): local Kokoro via sherpa-onnx,
        # or remote = a standard OpenAI /v1/audio/speech endpoint (the
        # owner-run Kokoro server at herp.local is a faithful subset;
        # api.openai.com works with tts-1 / gpt-4o-mini-tts).
        "tts_engine": "local",
        # Base URL; /v1/audio/speech is appended unless already present.
        "tts_endpoint": "",
        # Optional; sent as Bearer. Masked to "set" in the config GET.
        "tts_api_key": "",
        "tts_model": "kokoro",
        # One voice per stream (the chunking contract both servers state);
        # server-validated free text.
        "tts_voice": "af_heart",
        # Omitted from requests unless the user sets one (OpenAI 0.25-4.0,
        # Kokoro 0.5-2.0 - let the server validate its own range).
        "tts_speed": None,
        # Which dialect a remote engine speaks (#443): the standard
        # OpenAI /v1/audio/speech contract ("openai", the default - every
        # config written before #443 keeps today's behavior) or the
        # owner-run MOSS-TTS job API ("moss", NOT OpenAI-compatible -
        # POST /api/moss/generate + jobs + refs on herp.local). Local
        # Kokoro ignores this key.
        "tts_remote_api": "openai",
        # MOSS flavor: target language hint (the server's lang form field)
        # and the reference-clip name for zero-shot voice cloning. An
        # empty ref = reference-less synthesis; the MOSS "voice" IS the
        # ref clip, so Settings keeps tts_voice aligned with this.
        "tts_moss_lang": "en",
        "tts_moss_ref": "",
        # #451: no stored flag for this - speak.kokoro_voice() DERIVES the
        # Kokoro-shape gate from tts_engine + tts_model on every call, so
        # a Settings change applies without a restart.
    },
    # Persistent memory (ADR-0037): Settings toggle, enabled by DEFAULT
    # (issue #1254, superseding the #169 default-OFF decision of
    # 2026-09-30). Explicit stored false values stay OFF - the shallow
    # DEFAULTS merge never overrides a stored choice. When disabled the
    # memory tools are filtered from the schema, the prompt block is
    # suppressed, and stray calls are refused gracefully. The on-disk
    # store under ~/.yaah/memory/ is never touched by the toggle. (NOT a
    # bare flag: `memory_enabled` is taken by the scheduled-agent history
    # flag, #41.)
    "memory": {"enabled": True},
    # #1354: the incident log (.yaah/incidents.log) - the workspace's
    # plain-text record of surprise moments, enabled by DEFAULT. With
    # the flag off the file is never created (the writer checks the flag
    # on every append). Deleting the file disables nothing; the writer
    # recreates it on the next incident.
    "incidents_log": {"enabled": True},
    # Image generation via a stable-diffusion.cpp server (sd-server).
    # Deliberately NOT an entry in the chat providers map: an sd-server
    # can't serve chat turns, and load_config derives the chat connection
    # from whichever providers entry is active — a shared map could route
    # chats at it. The generate_image tool appears only while api_base is
    # set; blank = unconfigured = no image tool.
    # No size field in the block itself: the sampling keys below decide
    # sizes; oversized requests upscale server-side.
    "image_generation": {"provider": "sdcpp", "api_base": "",
                         "generation_defaults": {}},
    # generation_defaults (#411): OVERRIDES over the built-in sampling
    # defaults (#419: 1024x1024, steps 4, cfg 1.0) - cfg_scale, steps,
    # width, height, all optional; the caller always wins and unset keys
    # fall through to the built-ins. The server cannot report which
    # model is loaded, so the built-ins are klein-shaped and the
    # operator retunes them here for a different model. Example:
    #   {"cfg_scale": 1.5, "steps": 20, "width": 768, "height": 768}
    # LoRA support (#398): `lora_scan` holds the per-server classification
    # snapshot written by the settings-save scan (keyed by normalized
    # api_base); `lora_overrides` holds user-authored, SHA256-keyed KB
    # entries from the /loras slash command. Both ride save_config's merge;
    # neither is user-editable from Settings directly.
    "lora_scan": {},
    "lora_overrides": {},
    # Saved remote device metadata. Passphrases are intentionally never
    # persisted here; users re-enter them after a backend restart.
    "remote_devices": [],
    # LAN hosting (see backend/agent/remote.py + discovery.py). Hosting is
    # on by default; a host with no passphrase refuses remote exec.
    "remote": {
        "hosting_enabled": True,
        "passphrase": "",
        "display_name": "",
    },
    # Per-model context-window overrides (model id -> tokens). Wins over the
    # provider-reported value and the built-in table; set from Settings.
    # `model_context` (model id -> {context_window}) is the newer per-model
    # Settings map and takes precedence over the flat form.
    "context_window_overrides": {},
    "model_context": {},
    # Access mode gating tool execution (PLAN-access-modes.md): "ask" =
    # prompt before mutating/shell tools, "plan" = block them entirely,
    # "full" = run everything without confirmation. Read at gate time so a
    # header switch applies to the next tool call of a running turn.
    "access_mode": "ask",
    # Sub-agent routing: which provider/model sub-agents (spawn_agent)
    # chat through, independent of the parent conversation's provider.
    # "" = inherit the parent's provider (today's behavior). Otherwise a
    # provider name from `providers` (routes at that provider's model),
    # optionally "provider::model" to pin a model — same override syntax
    # as model_client._resolve_call_cfg. Keeps a local llama.cpp parent's
    # KV cache hot: sub-agent spawns stop competing for the same slot.
    "subagent_provider": "",
    # Scheduled agents (issue #41) GLOBAL settings: failed fires retry with
    # backoff up to retry_count times. Per-agent settings live in the
    # SQLite `agents` table, not here.
    "agents": {
        "retry_count": 2,
        "retry_backoff_minutes": 5,
    },
    # Windows Sandbox integration (backend/agent/sandbox.py): disposable
    # test VMs for live verification + a persistent dev toolkit mounted
    # read/write into every sandbox (installs there persist to the host).
    "sandbox": {
        # Feature on by default (Windows only); false short-circuits the
        # sandbox tools with an explanatory error.
        "enabled": True,
        # Persistent toolkit dir; "" = ~/.yaah/toolkit. Mounted R/W into
        # every sandbox and prepended to the sandbox PATH.
        "toolkit_dir": "",
        # .wsb knobs.
        "networking": "Enable",
        "memory_mb": 8192,
        # "auto" disables vGPU on multi-GPU hosts (0x80072746 crash class).
        "vgpu": "auto",
        # Transparent one-shot reboot when the VM dies mid-session.
        "auto_reboot_on_crash": True,
        # Map the workspace into the sandbox (R/W) at Desktop\ws.
        "map_workspace": True,
        # How long sandbox_test waits for the first boot to signal ready.
        "startup_timeout": 180,
        # Live sandbox preview (#116): the preview always lives inside
        # yaah's client area and follows the yaah window (user round 3);
        # there is no pin toggle anymore.
    },
    # Windows-MCP integration (#961): master on/off switch for the
    # windows-mcp MCP surface, which spans both the sandbox GUI layer
    # (the vendored server auto-started inside each VM) and host-side
    # control (#959). True by default; false short-circuits every MCP
    # code path, mirroring how the sandbox tools gate on `sandbox.enabled`.
    # This is a power switch, NOT a user-registered-MCP-server surface
    # (the removed #957 feature) — no server registration lives here.
    "mcp": {
        # Master switch (sandbox GUI layer + host-side control). True by
        # default: the sandbox GUI layer has always auto-started.
        "enabled": True,
        # Host-side control (#959, ADR-0020): the agent may drive THIS
        # machine's real desktop. OFF by default — it is a high-risk
        # capability by design, so the first enable is an explicit user
        # act in Settings. The sandbox GUI layer is NOT affected by this
        # sub-flag (it rides on the master switch).
        "host": {
            "enabled": False,
        },
    },
}

DEFAULT_PROVIDER = {
    "api_base": "https://api.openai.com/v1",
    "api_key": "",
    "model": "gpt-4o",
    # #1247: per-provider TLS opt-in for https endpoints fronted with a
    # self-signed certificate (LAN llama.cpp behind a TLS proxy). False =
    # httpx verifies the cert against the environment's CA bundle, the
    # default for every provider including cloud ones. True skips
    # verification for THIS provider only - never a global switch.
    "allow_self_signed": False,
    # Static system prompt is now unconditional for all providers.
    # Each conversation freezes its system prompt on the first model call
    # and replays the same bytes on every later turn (per-turn dynamic
    # appends move out of the prompt). For local prefix-caching providers
    # (llama.cpp) this is the difference between seconds and a ~45-minute
    # re-prefill — the cache is strict-prefix, so any head mutation kills it.
    # For other providers, this also prevents unnecessary prompt rebuilds.
}


def _migrate(raw: dict) -> dict:
    """Synthesize a providers map from a legacy flat config (only when
    legacy fields actually exist — a fresh install starts with NO
    providers and the user configures the first one)."""
    if isinstance(raw.get("providers"), dict) and raw["providers"]:
        return raw
    if not any(k in raw for k in ("api_base", "api_key", "model")):
        return raw
    providers = {
        "openai": {
            "api_base": raw.get("api_base") or DEFAULT_PROVIDER["api_base"],
            "api_key": raw.get("api_key") or "",
            "model": raw.get("model") or DEFAULT_PROVIDER["model"],
        }
    }
    raw["providers"] = providers
    raw["active_provider"] = "openai"
    # Drop the flat fields so they never shadow the merged view
    for k in ("api_base", "api_key", "model"):
        raw.pop(k, None)
    return raw


def load_config() -> dict:
    """Merged config: providers map + top-level fields derived from the
    active provider (api_base/api_key/model), so existing callers that read
    cfg['api_base'] etc. keep working unchanged."""
    cfg = dict(DEFAULTS)
    raw: dict = {}
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raw = {}
    raw = _migrate(raw or {})
    cfg.update(
        {k: v for k, v in raw.items() if k not in ("api_base", "api_key", "model")}
    )
    cfg.setdefault("providers", {})
    cfg.setdefault("active_provider", "")

    providers = {
        name: {**DEFAULT_PROVIDER, **(p or {})} for name, p in cfg["providers"].items()
    }
    active = cfg.get("active_provider")
    if active not in providers:
        # Empty map = fresh install, nothing configured yet.
        active = next(iter(providers), "")
    # #1247: coerce the TLS opt-in to a strict bool at the ONE load seam.
    # The flag disables certificate verification, so only the literal
    # True may grant it: a hand-edited config storing a truthy non-bool
    # (e.g. the string "false") must never reach a client constructor as
    # "verified off". Consumers (model_client, providers, main's save
    # diff) then compare plain bools; API saves are unaffected (pydantic
    # already coerces ProviderEntry).
    for _p in providers.values():
        _p["allow_self_signed"] = _p.get("allow_self_signed") is True
    cfg["providers"] = providers
    cfg["active_provider"] = active

    # Environment overrides everything (active provider only)
    ap = providers.get(active) if active else None
    if ap is None:
        # Derived single-provider view stays blank; model_client turns a
        # chat attempt into a clear "configure a provider" error.
        cfg.update({"api_base": "", "api_key": "", "model": ""})
        return cfg
    ap["api_base"] = os.environ.get("AGENT_API_BASE", ap["api_base"])
    ap["api_key"] = os.environ.get("AGENT_API_KEY", ap["api_key"])
    ap["model"] = os.environ.get("AGENT_MODEL", ap["model"])

    # #1256: the self-signed waiver is BOUND to the effective endpoint.
    # An AGENT_API_BASE override replaces the effective URL of the active
    # provider without the operator having re-approved that endpoint, so
    # the grant does not apply when the effective api_base differs from
    # the endpoint the checkbox was confirmed against (stored as
    # self_signed_api_base). Re-approving (a save carrying the literal
    # True) re-binds the waiver to the current endpoint. A grant WITHOUT
    # a binding record (hand-edited config) fails closed here too - no
    # record means the endpoint was never approved; one re-approval save
    # binds it.
    if ap.get("allow_self_signed") is True and \
            ap.get("self_signed_api_base") != ap["api_base"]:
        ap["allow_self_signed"] = False

    # Derived top-level view for callers that expect a single provider
    cfg["api_base"] = ap["api_base"]
    cfg["api_key"] = ap["api_key"]
    cfg["model"] = ap["model"]
    return cfg


def set_active_model(provider: str, model: str):
    """Select a model from a provider's group: makes that provider active and
    remembers the model it was last used with (Q6)."""
    cfg = load_config()
    if provider not in cfg["providers"]:
        return
    save_config(
        {
            "active_provider": provider,
            # #1257 review: this write ships the effective provider view back
            # (every block, including ones load_config cleared or retained for
            # a non-active provider). The merge must not read that copy as
            # trust authority: _preserve_trust makes it keep the STORED
            # allow_self_signed / self_signed_api_base verbatim, so a model
            # pick neither re-binds another provider's stale grant nor turns
            # a transient AGENT_API_BASE suppression into a durable revocation
            # of the active provider's valid approval.
            "_preserve_trust": True,
            "providers": {
        **{n: p for n, p in cfg["providers"].items() if n != provider},
        provider: {**cfg["providers"][provider], "model": model},
            },
        }
    )


def set_last_workspace(workspace: str):
    """Remember the workspace the UI last used (Q: persist across restarts).

    Issue #1109: this runs on EVERY turn. Skip the write when the stored
    value already matches (casefold: the registry dedupes paths
    case-insensitively, so C:/Proj and c:/proj are the same workspace) -
    two turns in the same workspace cause one write, not two."""
    ws = (workspace or "").strip()
    if not ws or ws == ".":
        return
    if (load_config().get("last_workspace") or "").strip().casefold() == ws.casefold():
        return
    save_config({"last_workspace": ws})


class ConfigSaveError(ValueError):
    """A save_config write the merge cannot honor. The API seam turns this
    into a 400; internal callers must not produce one (a literal-True
    waiver save must carry the api_base it approves - #1256 review)."""


def save_config(updates: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    current: dict = {}
    if CONFIG_PATH.exists():
        try:
            current = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            current = {}
    current = _migrate(current or {})

    incoming_providers = updates.get("providers")
    if isinstance(incoming_providers, dict):
        # The incoming map is authoritative for membership: a provider absent
        # from it was deleted in the UI and must not be resurrected here.
        # Merge keys only for providers still present — an absent/blank key
        # never wipes a saved one.
        saved = current.get("providers", {})
        merged = {}
        for name, p in incoming_providers.items():
            base = saved.get(name, {})
            # #1257 review: model-only writes preserve stored trust state.
            _preserve_trust = updates.get("_preserve_trust") is True
            new = {
                **base,
                **{k: v for k, v in (p or {}).items() if v not in (None, "")},
            }
            # explicit removal of a key is not supported via merge; blank keeps old
            # #1247: the TLS waiver persists ONLY as the literal True the
            # sender deliberately carried. A save that omits the key or
            # sends a non-True value leaves the stored state untouched, so
            # a stale UI draft replaying cached provider fields can never
            # resurrect a withdrawn waiver (the merge above would otherwise
            # let an old draft's `true` overwrite a fresh `false`).
            # #1257 review: a MODEL-SELECTION write (set_active_model) ships
            # the whole provider map back through the effective load view.
            # That view is not an approval: load_config may have CLEARED the
            # active provider's stale grant (env override) and RETAINS a
            # non-active provider's stale flag/binding. Treating the copied
            # flag as fresh approval would re-bind it to the saved URL - or
            # write the effective False back and delete a still-valid on-disk
            # approval as a durable revocation. A write that only changes the
            # model must not exercise trust authority, so this seam preserves
            # the STORED trust state verbatim for such writes.
            _stored_trust = base.get("allow_self_signed") is True
            _stored_binding = base.get("self_signed_api_base")
            _trust_write = _preserve_trust and (p or {}).get("model") is not None
            if _trust_write:
                # A model-selection write: the STORED trust state wins
                # verbatim, whatever the effective view carried.
                if _stored_trust:
                    new["allow_self_signed"] = True
                    if isinstance(_stored_binding, str):
                        new["self_signed_api_base"] = _stored_binding
                    else:
                        new.pop("self_signed_api_base", None)
                else:
                    # No stored grant: the merged view's copied flag (the
                    # effective view can carry False after an env-override
                    # suppression, or a retained True for a non-active
                    # provider) must not persist either way.
                    new.pop("allow_self_signed", None)
                    new.pop("self_signed_api_base", None)
            elif "allow_self_signed" in (p or {}):
                if (p or {}).get("allow_self_signed") is True:
                    # #1256: the grant is bound to the endpoint it was
                    # approved for - the saved block's effective api_base
                    # (the merged view of this save). A later api_base edit
                    # makes the binding stale, and load_config then drops
                    # the waiver for the unreviewed new endpoint until the
                    # operator re-approves (which re-binds). A save that
                    # carries NEITHER an explicit nor a stored api_base has
                    # no endpoint to approve: rejecting reports the
                    # condition instead of persisting a binding to "" that
                    # load_config would silently drop (#1256 review).
                    _base = new.get("api_base", "")
                    if not _base:
                        raise ConfigSaveError(
                            f"provider {name!r}: re-approving the "
                            "self-signed waiver requires an api_base "
                            "(this provider has none on file)"
                        )
                    new["allow_self_signed"] = True
                    new["self_signed_api_base"] = _base
                else:
                    new.pop("allow_self_signed", None)
                    # #1256: a withdrawn waiver takes its endpoint binding
                    # with it - re-approval writes a fresh one.
                    new.pop("self_signed_api_base", None)
            merged[name] = new
        current["providers"] = merged
        updates = {k: v for k, v in updates.items()
                   if k not in ("providers", "_preserve_trust")}

    # Issue #340: the sandbox block is user-owned. A write that flips it is
    # worth a permanent trace — this is the only sink that fires no matter
    # which path an agent takes (file tools, shell, or the config API).
    # Read BEFORE the merge below: after current.update(updates) the old
    # value is gone and no flip would ever be detected.
    if "sandbox" in updates and "sandbox" in current:
        old_on = bool((current["sandbox"] or {}).get("enabled", True))
        new_on = bool((updates["sandbox"] or {}).get("enabled", old_on))
        if old_on != new_on:
            logging.getLogger(__name__).warning(
                "sandbox.enabled changed via config write: %s -> %s",
                old_on, new_on,
            )
    current.update(updates)
    current.setdefault("providers", {})
    # An empty providers map is legitimate (fresh install, user hasn't
    # configured anything yet) — persist it as-is rather than re-seeding a
    # placeholder provider that 401s out of the box.
    if current.get("active_provider") not in current.get("providers", {}):
        current["active_provider"] = next(iter(current.get("providers", {})), "")
    # Keep the file in the new shape only
    for k in ("api_base", "api_key", "model"):
        current.pop(k, None)
    CONFIG_PATH.write_text(json.dumps(current, indent=2), encoding="utf-8")


def qualify_model_scope(value: str, active_provider: str = "") -> str:
    """#132: a stored chat scope must be COMPLETE ("provider::model") or EMPTY
    (follow the global default) — never a bare id. A bare id carries no
    routing provider, so the turn drifts to whichever provider the sidebar
    default points at later ("model not found" when the new provider doesn't
    host the id). Bare values qualify with the given active provider;
    qualified and empty values pass through untouched. Idempotent.

    active_provider "" resolves to the config's own active provider."""
    trimmed = (value or "").strip()
    if not trimmed:
        return ""
    if "::" in trimmed:
        return trimmed
    provider = active_provider or load_config().get("active_provider") or ""
    return f"{provider}::{trimmed}" if provider else trimmed
