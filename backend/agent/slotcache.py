"""Issue #557: disk-backed prompt cache via llama.cpp slot save/restore.

One cache point per (router, model, system prompt) "persona":

1. BASE bin - the bare system prompt, bootstrapped at the FIRST MESSAGE
   that needs it: at the turn-start gate (before any of the turn's model
   activity) a tiny auxiliary prefill of exactly the system prompt is
   sent, then the slot is saved under the persona's BASE name. Run
   completion is irrelevant - a crash or Stop right after the first
   message still leaves the BASE banked. From then on every NEW
   conversation on that persona restores the BASE at the gate instead of
   re-prefilling the system prompt.

   Issue #699: the bootstrap also runs when the preset is UNLOADED and
   the persona has no bins (first turn ever, or bins wiped). The gate
   warms the child first - the turn's real call autoloads it either way -
   and banks the BASE from that same load, instead of skipping and
   letting the costliest turn of the session prefill the whole head with
   nothing banked.

   ROUND-6 CORRECTION: the aux prefill MUST carry the same tool schemas
   the turn's real calls will. Chat templates render the tools block at
   the HEAD of the prompt, so a tools-less bank shares ~no prefix with
   any real call (live-diagnosed 2026-10-25: identical system text
   matched 1181/1192 tokens tool-less, 0/1448 with tools). The tools
   fingerprint is therefore part of the BASE bin's identity.

   ISSUE #1121: the tool set is NOT stable between turns (image-provider
   / memory / sandbox toggles, plan mode's exit_plan, install-git
   availability), and a fingerprinted identity re-minted the persona on
   every toggle - orphaning every banked bin and forcing a full re-
   bootstrap. Identity now keys on the tools NAMES (the template's
   tool-name block is what moves; descriptions only shrink the shared
   prefix marginally); the aux prefill still carries the FULL turn
   schemas. Residual churn (names actually added/removed) degrades
   exactly like a prompt-head change: the stale bin is invisible, the
   gate falls back to the persona BASE or re-bootstraps, and the old
   bin stays invisible behind the new identity.

2. Per-conversation bin - ONE stable file per conversation
   (conv-<id>.bin), OVERWRITTEN by the turn-end flush. Verified against
   llama.cpp source: the state save opens "wb" (truncate) and appends
   only its own checkpoint/draft appendix, so re-saving a name replaces
   the checkpoint cleanly. A conversation that went cold (child swap,
   restart, sibling eviction) restores its own last checkpoint instead
   of re-prefilling its whole history from the BASE.

   Issue #953 removed this (disk: ~712 GB of conv bins vs ~76 GB of BASE
   bins) but measured value by disk only - the conv bins were what kept
   MULTI-CHAT prefill low (issue #963): with BASE-only, every resumed
   conversation re-prefills its full history and concurrent chats evict
   one another. This revert restores the conv checkpoint AND bounds the
   LEDGER per persona (oldest-first, CONV_BIN_MAX_BYTES ceiling). That
   is a ledger-only guarantee (the PR's wording): pruning ledger-orphans
   bins - the router exposes no delete action (#557) and the files live
   on the router host - so the checkpoint FILES stay behind and the disk
   accumulation that motivated #953 can still return; the cap bounds
   what is ever RESTORED, not the router's disk usage.

The gate runs BEFORE the turn's first model call - never mid-run - and
the flush only after the turn's model activity is done. Both are
best-effort by contract: any doubt degrades to "no cache", never raises.

ISSUE #1148 - ROUTER SLOT SEMANTICS (why every action targets a slot
instead of hardcoding slot 0):

On a child spawned with ``--parallel 2`` the router's ``/slots`` returns
ALL slots of the loaded child and the ``?model=`` filter does not narrow
them (ggml-org/llama.cpp#22373 and #18703 - both closed, not planned;
the OpenAI-style API has no "use slot N" parameter). Slot placement is
therefore NOT controllable: the router parks requests wherever it likes.
The turn's small auxiliary completions (title, completion verifier)
routinely land on slot 0 while the conversation itself runs on slot 1 -
a slot-0-hardcoded module then saves the auxiliary leftovers as the
conversation bin (a 309-token "conv" bin for a 55k-token conversation,
live-diagnosed on herp 2026-12-10), the hot-check compares against a
slot the conversation never touches, and the restore puts the bin where
the conversation never looks (full re-prefill every run).

YAAH can only OBSERVE where things landed, so the conversation's slot
is tracked, never commanded:

- After every save/restore the observed slot is remembered in-process
  (the volatile per-process state), trusted while the worker lives (the
  boot fingerprint is unchanged - a child swap invalidates it).
- When the memory is dead (worker restart, YAAH restart) the fallback is
  biggest-desk detection: the idle slot with the largest
  ``n_prompt_tokens`` (#1148 live shape: 309 vs 55936).
- The growth-gate (#1123) measures against the slot's own observed
  ``n_prompt_tokens`` when the ledger has no usable record, so the gate
  follows the conversation across child restarts instead of trusting a
  stale token count.

The flush's checkpoint runs BEFORE the turn's side calls (verifier,
then title) in loop.py (#1148): the conv-bin save photographs the
clean conversation prefix, never the slot an auxiliary completion
replaced. The checkpoint IS the pre-side-call flush (#963's ordering,
added while slot 0 was assumed) - still awaited inline at the same
spot in loop.py - retargeted by #1148 to save the conversation's
tracked slot instead of a hardcoded slot 0, so it can no longer
photograph whatever the side calls' leftovers happened to hold.
refresh_post_task() runs AFTER the side calls, re-reading the id_task
they advanced so the next gate's hot-check still matches.

ISSUE #1179 - CONTENT-VERIFY THE CONV BIN AT SAVE AND LOAD:

The llama-server slot save/restore API treats the filename as an opaque
string - the harness owns bin selection, so the harness must itself
prove the bin matches what it is about to restore (hash on save AND on
load; a mismatch is a cache miss). The BASE identity already does this
(base_bin_name re-hashes api+model+stable-core+tools at every gate).
The conv bin did not: its ledger entry carried only the prompt HEAD
key, so a bin whose covered prefix no longer exists in the replayed
conversation still restored. The live shape: a compaction fold rewrites
the replay to [summary + recent tail]; the conv bin saved the full
pre-fold prefix; every check passed (head unchanged, token size huge -
never junk) and the restore re-prefilled essentially everything past
the system block - a multi-GB disk read buying ~zero cached tokens.

The fix is a chain hash over the REPLAYED history (load_history()'s
output - post-fold, post-image-prune; exactly the bytes the server
prefilled): flush() fingerprints the history the turn just ran and
records chain_key + chain_len on the conv entry; the gate re-fingerprints
the current replay and restores the conv bin ONLY when the first
chain_len fingerprints still hash to chain_key. Append-only growth
(the normal case) keeps the prefix fingerprints identical, so
steady-state restores still hit. Any history rewrite - a fold, a
compaction watermark change - breaks the match and the gate falls back
to the BASE restore, which is always a valid prefix. Entries without a
chain_key (pre-#1179 saves, or a flush that saw no history) are
unverifiable and follow the same conservative fallback: BASE, never
the conv bin. The exempt tail (the newest messages) is left out of the
key: the slot checkpoint is a prefix - the server re-prefills the tail
delta anyway.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

# Personas with a shorter system prompt are not worth a disk round-trip:
# the BASE is only bootstrapped when the head is at least this big.
BASE_MIN_SYSTEM_CHARS = 1024

# Issue #963 (revert of #953): the conv-bin cap, in BYTES, per persona
# (one llama.cpp preset). After each turn-end conv save the LEDGER is
# pruned oldest-first down to this ceiling. A LEDGER-ONLY guarantee: the
# dropped bins stay on disk (no delete API, #557 - orphaning is the only
# cleanup), so this bounds what is ever restored, NOT the router's disk
# usage. 64 GiB holds ~20 live checkpoints at the ~3 GB size a 35B-class
# model's conv bins run at.
CONV_BIN_MAX_BYTES = 64 * 1024 * 1024 * 1024

# Issue #1123 (ADR-0034): the turn-end flush rewrites the FULL KV state
# to disk on every completed turn (~3 GB per bin for a 35B-class model,
# "wb"-truncate semantics), inline in the turn, even when the
# conversation grew by a few hundred tokens. Skip the save when the
# turn's measured context size (usage.prompt_tokens of the turn's last
# model call) grew by less than this since the token count the ledger's
# conv entry last recorded for this conversation. The stale-by-a-few-
# hundred-tokens bin is nearly as good as a fresh one: the next turn's
# hot path proves the slot still holds the prefix, and a cold restore
# re-prefills only the delta. ADR-0034 leaves the exact number to
# measurement; this is the first anchored estimate.
CONV_SAVE_MIN_TOKEN_GROWTH = 512

# Issue #1122: fallback bytes-per-token for a save response that reports
# tokens but no n_written (the module docstring's ~3 GB/bin sizing is the
# anchor: ~30 bytes per token covers both f16 and q8 KV shapes with
# margin; an UNDER-count is what poisons the prune, so round up).
_BYTES_PER_TOKEN_ESTIMATE = 32


# ---------------------------------------------------------------------------
# Volatile per-process slot state
# ---------------------------------------------------------------------------

_SLOT_STATE: dict[str, dict] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


def _state_key(api_base: str, model: str) -> str:
    return f"{api_base}::{model}"


def slot_lock(api_base: str, model: str) -> asyncio.Lock:
    return _LOCKS.setdefault(_state_key(api_base, model), asyncio.Lock())


def reset_state() -> None:
    _SLOT_STATE.clear()
    _LOCKS.clear()


def _slug(text: str) -> str:
    out = []
    for ch in text:
        out.append(ch if ch.isalnum() else "-")
    return "".join(out)[:80]


def _validated_n_written(save_resp: dict, n_saved: int) -> int:
    """Issue #1122: a save response that reports tokens but no byte
    count must not land in the ledger as a zero-byte entry. The prune
    math trusts n_written; a zero-byte conv bin is invisible to the
    ceiling while the file it names occupies real disk. When n_written
    is missing or zero, estimate it from the token count (the module
    docstring's own ~3 GB/bin sizing is the anchor) so the ledger entry
    carries a non-zero, conservative byte count."""
    n_written = int(save_resp.get("n_written") or 0)
    if n_written > 0:
        return n_written
    estimate = n_saved * _BYTES_PER_TOKEN_ESTIMATE
    log.warning(
        "slotcache: save reported %d tokens but no n_written; "
        "recording estimate %d bytes", n_saved, estimate,
    )
    return estimate


# ---------------------------------------------------------------------------
# Ledger (bin registry under ~/.yaah/slotcache/<api>/<model>.json)
# ---------------------------------------------------------------------------


def _ledger_path(api_base: str, model: str) -> Path:
    from backend.agent.config import CONFIG_PATH

    root = Path(CONFIG_PATH).parent  # ~/.yaah (or the test redirect)
    return root / "slotcache" / _slug(api_base) / f"{_slug(model)}.json"


def _bank_pin(api_base: str, model: str, conversation_id: int,
              slot_id: int) -> None:
    """Issue #1305: record the conversation's HARD PIN in the ledger.

    The pin is the slot the conversation's last successful slot action
    (save/restore) targeted. Every gate that lands an action on a desk
    re-banks it, so the pin tracks the conversation's real home; the
    next gate's probe selects the pinned desk (when idle) instead of
    guessing with biggest-desk - and because the pin lives in the
    ledger file it survives a backend restart.

    The pin dies with a server boot change on its own: a boot swap
    invalidates the in-process memory (boot fingerprint), and a pin
    recorded while the router showed a DIFFERENT slot count names a
    desk that may no longer exist - the probe ignores a pin outside the
    observed snapshot's id range, so a re-spawned child with fewer
    slots never targets a phantom desk. Bins are per-boot on the
    router's disk; the pin only names the desk, never the bin, so a
    stale pin can at worst misdirect a restore onto a desk holding a
    sibling's leftovers - and the erase-then-restore path bounds that
    damage to one cold prefill (the sibling's bin is untouched on the
    router's disk).

    Best-effort by contract: a ledger write failure never breaks the
    turn (same discipline as every other ledger touch in this module)."""
    try:
        # Issue #1349 review: the STRICT read - a failed read (None)
        # skips the write outright. The old shape treated a failed
        # read_ledger() as an empty ledger and persisted a pins-only
        # snapshot, REPLACING the on-disk file (bins, records and every
        # other pin included) before the empty-reread guard downstream
        # could see anything. A genuinely missing file still creates the
        # ledger from nothing ({} - the first-boot case).
        ledger = _read_ledger_strict(api_base, model)
        if ledger is None:
            log.warning(
                "slotcache: ledger read failed before the pin bank for "
                "conv %s - skipping the write so the on-disk ledger is "
                "not replaced",
                conversation_id,
            )
            return
        pins = ledger.get("pins")
        if not isinstance(pins, dict):
            pins = {}
        entry = pins.get(str(conversation_id))
        if isinstance(entry, dict) and entry.get("slot") == slot_id:
            return  # already pinned here - no rewrite churn
        pins[str(conversation_id)] = {"slot": slot_id, "ts": time.time()}
        ledger = dict(ledger)
        ledger["pins"] = pins
        _write_ledger(api_base, model, ledger)
    except OSError as e:  # noqa: BLE001 - best-effort, never fatal
        log.warning("slotcache: pin ledger write failed: %s", e)


def _read_pin(api_base: str, model: str, conversation_id: int) -> int | None:
    """Issue #1305: the conversation's pin, or None when absent/malformed.
    Read-only and cheap; a failed read degrades to None (no pin, no harm)."""
    try:
        # Issue #1349 review: the strict read - a failed read is None,
        # which degrades to "no pin" exactly like the old swallow.
        ledger = _read_ledger_strict(api_base, model)
    except Exception:  # noqa: BLE001 - a pin read never raises
        return None
    if ledger is None:
        return None
    pins = ledger.get("pins")
    if not isinstance(pins, dict):
        return None
    entry = pins.get(str(conversation_id))
    if not isinstance(entry, dict):
        return None
    slot = entry.get("slot")
    if isinstance(slot, int):
        return slot
    if isinstance(slot, str) and slot.isdigit():
        return int(slot)
    return None


def read_ledger(api_base: str, model: str) -> dict:
    """Read the persona's ledger. Issue #1122: a ledger that fails to
    parse is QUARANTINED, not silently replaced. The old reader returned
    {} on a parse error (by design, given the atomic-write discipline),
    but the next _upsert_bin + _write_ledger then REPLACED the file with
    a one-entry version - an external truncation or a partial file was
    read as empty and made permanent, orphaning every bin in the lost
    ledger (#975 ROUND6C had to repair that divergence by hand). The
    unreadable file is renamed aside (.corrupt-<epoch>) so the content
    stays recoverable and the divergence is visible; the OSError path
    (missing file) is the normal first-boot case and stays silent. A
    quarantine rename failure degrades to {} but is logged.

    Issue #1349 review: a FAILED read (OSError) is indistinguishable
    from a missing file in this shape - both yield {}. Read-modify-write
    sites that must never persist from a failed read use
    _read_ledger_strict() instead, which returns None for a failed read
    and {} only for a genuinely missing file."""
    path = _ledger_path(api_base, model)
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as e:
        log.warning("slotcache: ledger read failed: %s", e)
        return {}
    except ValueError:
        try:
            quarantined = path.with_name(
                f"{path.name}.corrupt-{time.time_ns()}"
            )
            os.replace(path, quarantined)
            log.warning(
                "slotcache: ledger corrupt - quarantined as %s", quarantined
            )
        except OSError as e:
            log.warning(
                "slotcache: ledger corrupt and quarantine failed: %s", e
            )
        return {}
    if not isinstance(data, dict):
        try:
            quarantined = path.with_name(f"{path.name}.corrupt-{time.time_ns()}")
            os.replace(path, quarantined)
            log.warning(
                "slotcache: ledger not a JSON object - quarantined as %s",
                quarantined,
            )
        except OSError as e:
            log.warning(
                "slotcache: ledger invalid and quarantine failed: %s", e
            )
        return {}
    return data


def _read_ledger_strict(api_base: str, model: str) -> dict | None:
    """Issue #1349 review: the read-modify-write variant of read_ledger.

    A read that FAILS (OSError) returns None - the caller must skip its
    write, because persisting from a failed read would REPLACE the
    on-disk ledger with a snapshot built from nothing, destroying the
    pins, bins and records the file still holds (the file on disk is
    untouched by a failed read). A genuinely MISSING file returns {} -
    the normal first-boot case, where creating the ledger from nothing
    is correct. A corrupt/invalid file follows read_ledger's quarantine
    discipline (renamed aside, {} returned): the file was replaced by
    the quarantine rename, so writing from {} does not destroy live
    content."""
    path = _ledger_path(api_base, model)
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as e:
        log.warning("slotcache: strict ledger read failed: %s", e)
        return None
    except ValueError:
        try:
            quarantined = path.with_name(
                f"{path.name}.corrupt-{time.time_ns()}"
            )
            os.replace(path, quarantined)
            log.warning(
                "slotcache: ledger corrupt - quarantined as %s", quarantined
            )
        except OSError as e:
            log.warning(
                "slotcache: ledger corrupt and quarantine failed: %s", e
            )
        return {}
    if not isinstance(data, dict):
        try:
            quarantined = path.with_name(
                f"{path.name}.corrupt-{time.time_ns()}"
            )
            os.replace(path, quarantined)
            log.warning(
                "slotcache: ledger not a JSON object - quarantined as %s",
                quarantined,
            )
        except OSError as e:
            log.warning(
                "slotcache: ledger invalid and quarantine failed: %s", e
            )
        return {}
    return data


def _write_ledger(api_base: str, model: str, ledger: dict) -> None:
    path = _ledger_path(api_base, model)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic replace (issue #557 review): a torn in-place write would
        # read back as {} on next boot, orphaning every bin in the ledger.
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(ledger, indent=1), "utf-8")
        os.replace(tmp, path)
    except OSError as e:
        log.warning("slotcache: ledger write failed: %s", e)


def hash10(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def tools_fingerprint(tools: list | None) -> str:
    """Stable short hash of the turn's tool NAMES (not the full schemas).

    Issue #1121: the tool set legitimately changes between turns - an
    image-provider toggle, the memory/sandbox switches, plan mode's
    exit_plan, install-git availability. Hashing the full schemas
    re-minted the persona identity on every toggle: every banked bin
    (BASE and conv) went invisible, the next conversation paid a full
    aux re-bootstrap, and the orphans accumulated with no delete API
    (#557). The template's tools block moves when a tool is ADDED or
    REMOVED (the names), so the names are the churn-sensitive part of
    the identity; a description-only edit (the #770 bg-warn swap) keeps
    the name set and therefore the persona. A restored bin under a
    slightly different tool description still shares the system head, so
    the prefix matcher absorbs it - the round-6 failure mode was a
    DIFFERENT tools block at the head (0/1448 cached), not a reworded
    field.
    """
    names = sorted(
        (s or {}).get("function", {}).get("name", "") for s in (tools or [])
    )
    return hash10(json.dumps(names))


def stable_core(system_prompt: str) -> str:
    """Issue #639: the volatile-tail-free prefix of the prompt head.

    The head embeds live content AFTER its stable core (project notes from
    AGENTS.md, the persistent-memory index, plan/sandbox policy notes -
    loop.py appends those blocks per turn). Hashing the full bytes gave
    every memory save / landed commit / mode toggle a NEW persona
    identity: the ledger minted 12 BASEs in 4 days on one preset and each
    mint paid an inline ~11.5k-token aux prefill. Identity therefore keys
    on the stable core only; volatile-tail drift is absorbed by the
    server's prefix matcher (it re-prefills only past the changed block).

    Issue #975: the cut anchors on the FIRST ``\\n\\n---\\n\\n`` separator
    that is followed by a volatile marker - the start of the volatile
    REGION, and the cut EXCLUDES the separator (it is the first byte of
    the volatile region, not stable-core content). The old earliest-marker
    cut flipped the identity whenever the earliest marker was absent (no
    AGENTS.md -> no ``# Project notes (`` marker): the first memory save
    moved the cut point and re-minted the BASE, orphaning the old bin and
    the conversation's own conv checkpoint. A marker-free prompt is
    core-exact passthrough.
    """
    markers = (
        "# Project notes (",
        "# Persistent memory (yours",
        "# Access mode: PLAN",
        "# Scheduled agent: sandbox-only policy",
    )
    sep = "\n\n---\n\n"
    # The appends are ordered (notes -> memory -> policy), but the anchor
    # must not depend on WHICH marker is present: scan for the first
    # separator whose tail begins with any marker.
    pos = system_prompt.find(sep)
    while pos != -1:
        # startswith(tuple, offset) checks the marker prefixes in place -
        # slicing the tail here would copy the remaining prompt per
        # separator (quadratic on separator-heavy prompts, CodeRabbit #1050).
        if system_prompt.startswith(markers, pos + len(sep)):
            return system_prompt[:pos]
        pos = system_prompt.find(sep, pos + 1)
    return system_prompt


def base_bin_name(
    api_base: str, model: str, system_prompt: str, tools: list | None = None,
) -> str:
    # tools_fingerprint() folds the tool NAMES into the identity: the
    # pre-fingerprint names (sys-<hash of api+model+prompt>) and the
    # full-schema fingerprint names (#1121's pre-fix form) cannot be
    # produced by this function anymore, so every pre-fix tools-fingerprinted
    # bin orphans naturally (there is no bin-delete API - orphaning IS the
    # cleanup).
    # Issue #639: the prompt side of the identity is the STABLE CORE, not
    # the full bytes - a volatile-tail change (memory index, AGENTS.md,
    # plan/sandbox notes) must keep the persona's bin name. The full
    # prompt still drives the aux prefill and the MIN_SYSTEM_CHARS gate.
    return (
        f"sys-{hash10(api_base + model + stable_core(system_prompt))}"
        f"-{tools_fingerprint(tools)}.bin"
    )


def conv_bin_name(conversation_id: int) -> str:
    return f"conv-{int(conversation_id)}.bin"


# ---------------------------------------------------------------------------
# Issue #1179: the conv bin's content chain - hash on save AND on load.
#
# The server treats the bin filename as an opaque string, so bin selection
# is the harness's job and the only honest way to pick is to fingerprint
# the content the bin covered at save time and compare it against the
# content about to be restored at load time. The fingerprint rides the
# LEDGER (the sidecar index - the bins themselves carry no metadata the
# server would return), computed over the REPLAYED history (load_history()'s
# output: post-compaction-fold, post-image-prune) because that is exactly
# the token stream the slot prefilled.
#
# Per-message fingerprints instead of one whole-content hash: the normal
# steady state is append-only growth, so the first N messages' fingerprints
# are identical across turns and the prefix hash still matches after the
# conversation grows. A whole-content hash would flip on every turn and
# disable conv restores entirely.
#
# The exempt tail: the newest CHAIN_TAIL_EXEMPT messages are left out of
# the key. The slot checkpoint is a PREFIX - the server re-prefills
# whatever tail the conversation appended since the save anyway - so the
# tail's content is not part of what the bin must match. The fingerprint
# counts messages, not turns: every replayed message (user, assistant,
# tool) is one link.
# ---------------------------------------------------------------------------

# The newest messages left out of the chain key (see above). 4 covers the
# common end-of-turn shape (user + assistant-with-tool-calls + tool result
# + final assistant) with margin.
CHAIN_TAIL_EXEMPT = 4


def _msg_fingerprint(msg: dict) -> str:
    """One link of the chain: a message's role + tool ids + full content.

    The FULL body is hashed - no head/tail slicing: a middle edit in a
    long tool result must move the fingerprint too (the checkpoint's
    proof is only as strong as the weakest link). Linear in the total
    bytes, so the cost is a few ms on MB-scale transcripts, twice a
    turn. Tool-call ARGUMENTS are part of the prefilled prompt (a remote
    snapshot can retain a call's id and name while changing what it
    passed), so the whole tool_calls list is serialized in."""
    role = str(msg.get("role") or "")
    tc_id = str(msg.get("tool_call_id") or "")
    tcs = msg.get("tool_calls")
    tc_sig = ""
    if isinstance(tcs, list):
        tc_sig = json.dumps(
            [
                {
                    "id": (t or {}).get("id", ""),
                    "function": (t or {}).get("function") or {},
                }
                for t in tcs
                if isinstance(t, dict)
            ],
            sort_keys=True,
        )
    content = msg.get("content")
    if isinstance(content, list):
        # Parts list (image-bearing messages): the text parts in full,
        # plus the count of non-text parts - the image URL strings are
        # the stable identity, the pixel payload is not in the prompt.
        texts = [
            str(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        joined = "\n".join(texts)
        other = sum(
            1 for p in content
            if not (isinstance(p, dict) and p.get("type") == "text")
        )
        shape = f"parts:{len(content)}:{other}"
    else:
        joined = str(content or "")
        shape = "text"
    body = f"{role}|{tc_id}|{tc_sig}|{shape}|{joined}"
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def history_chain_digests(history: list | None) -> list[str]:
    """Per-message fingerprints of the REPLAYED history (loop.load_history()
    output). Empty for None / no messages."""
    if not history:
        return []
    return [_msg_fingerprint(m) for m in history if isinstance(m, dict)]


def chain_key_of(history: list | None) -> tuple[str, int] | None:
    """(chain_key, chain_len) over the history's NON-EXEMPT prefix: the
    combined hash of every fingerprint except the newest
    CHAIN_TAIL_EXEMPT. None when there is nothing to key (no history, or
    every message is exempt)."""
    digests = history_chain_digests(history)
    keep = digests[: max(0, len(digests) - CHAIN_TAIL_EXEMPT)]
    if not keep:
        return None
    key = hashlib.sha256("".join(keep).encode("ascii")).hexdigest()[:20]
    return key, len(keep)


def _chain_entry_key(entry: dict) -> tuple[str, int] | None:
    """The (key, length) a ledger entry recorded, or None when it carries
    none (pre-#1179 entry, or a save with no keyable history)."""
    key = entry.get("chain_key")
    length = entry.get("chain_len")
    if not isinstance(key, str) or not key:
        return None
    try:
        n = int(length)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return key, n


def chain_matches(entry: dict, history: list | None) -> bool | None:
    """True when the entry's recorded chain still matches the current
    replay's prefix; False on a definite mismatch; None when the entry is
    UNVERIFIABLE (no recorded chain). None and False are decided by the
    caller the same way for restore eligibility - the distinction exists
    for the logs."""
    rec = _chain_entry_key(entry)
    if rec is None:
        return None
    digests = history_chain_digests(history)
    key, n = rec
    if len(digests) < n:
        # The replay SHRANK below the saved prefix (a fold landed, rows
        # dropped): the saved prefix is gone - definite mismatch.
        return False
    joined = "".join(digests[:n])
    return (
        hashlib.sha256(joined.encode("ascii")).hexdigest()[:20] == key
    )


def _n_obs(slot: dict | None) -> int:
    """The slot's observed prompt size, 0 when absent/unparseable."""
    try:
        return int((slot or {}).get("n_prompt_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _conv_bin_rejected(conv_tokens: int, base_tokens: int, observed: int) -> str | None:
    """#1148 junk-bin signature: a conv bin banked at the BASE's token
    size, or far below the conversation's last-known size, is aux
    leftovers - never a restore candidate.

    ``observed`` is the slot's n_prompt_tokens (the conversation's real
    size while the slot holds it; 0 when unknown - no soft check then).
    ``base_tokens`` is the BASE entry's size. Returns a log reason, or
    None when the bin is a legitimate checkpoint: a small conversation
    whose bin matches what the slot observes is real, never junk."""
    if base_tokens and conv_tokens == base_tokens:
        return f"matches the BASE token size ({base_tokens})"
    if observed and conv_tokens < observed // 4:
        return (
            f"far below the last-known conversation size "
            f"({conv_tokens} < {observed})"
        )
    return None


def _bin_entry(ledger: dict, name: str) -> dict | None:
    for entry in ledger.get("bins", []):
        if entry.get("file") == name:
            return entry
    return None


def _base_entry_verified(entry: dict | None) -> bool:
    """Review round 10 (CodeRabbit #1447): a BASE bin is a restore
    candidate ONLY when its ledger entry carries the post-save
    attribution receipt (``attrib.verified``) - the save's verification
    read confirmed the desk it wrote. Ledger membership ALONE does not
    verify a legacy entry: bins written before this receipt existed
    have no ``attrib`` block, and membership cannot prove their content
    passed any attribution check. Unverified entries are ineligible -
    the turn bootstraps a fresh BASE (the conservative direction, the
    same policy #1179 applies to unverifiable conv bins). One cold
    prefill re-banks a verified entry over the legacy one."""
    if not entry:
        return False
    return bool((entry.get("attrib") or {}).get("verified"))


def _drop_bin(ledger: dict, name: str) -> dict | None:
    """Remove one bin entry from the ledger. Returns the updated ledger,
    or None when the entry was not present (nothing to write)."""
    bins = ledger.get("bins", [])
    kept = [b for b in bins if b.get("file") != name]
    if len(kept) == len(bins):
        return None
    ledger["bins"] = kept
    return ledger


def _upsert_bin(ledger: dict, entry: dict) -> dict:
    bins = [b for b in ledger.get("bins", []) if b.get("file") != entry["file"]]
    bins.append(entry)
    bins.sort(key=lambda b: b.get("ts") or 0)
    ledger["bins"] = bins
    return ledger


def _prune_conv_bins(
    ledger: dict,
    max_bytes: int = CONV_BIN_MAX_BYTES,
    current_base: str | None = None,
) -> dict:
    """Issue #963: bound the per-persona conv-bin accumulation.

    Drops the OLDEST conv entries (kind == "turn") first until their
    combined recorded bytes fit under the ceiling. A LEDGER-ONLY bound:
    dropping an entry orphans the checkpoint file - it can no longer be
    restored - but the file itself stays on the router (there is no
    bin-delete action, #557, and the files live on the router host), so
    the disk the files occupy is NOT reclaimed by this; the files are
    the user's to sweep (or a future #557 delete API reclaims them).
    BASE entries are never touched - the BASE is the persona's
    bootstrap and its bytes are small and constant. Returns the updated
    ledger, or None when nothing was dropped (nothing to write).

    Issue #1121: with ``current_base`` (the persona's CURRENT base bin
    name), conv entries whose ``prompt_key`` no longer matches it are
    dropped FIRST - a conv bin banked under a stale prompt head can
    never be restored again (decide() gates on prompt_key == base), so
    it is dead ledger weight, and a tool-set toggle that re-mints the
    persona used to strand every conv bin of the old persona forever.
    """
    bins = ledger.get("bins", [])
    stale_dropped = False
    if current_base is not None:
        stale = [
            b for b in bins
            if b.get("kind") == "turn"
            and str(b.get("file", "")).startswith("conv-")
            and b.get("prompt_key") != current_base
        ]
        if stale:
            names = {b["file"] for b in stale}
            kept = [b for b in bins if b.get("file") not in names]
            ledger = dict(ledger)
            ledger["bins"] = kept
            stale_dropped = True
            log.info(
                "slotcache: dropped %d stale-prompt-key conv bin(s) "
                "(persona re-minted, #1121)", len(names),
            )
    convs = [
        b for b in ledger.get("bins", [])
        if b.get("kind") == "turn" and str(b.get("file", "")).startswith("conv-")
    ]
    if not convs:
        return ledger if stale_dropped else None
    total = sum(int(b.get("n_written") or 0) for b in convs)
    if total <= max_bytes:
        return ledger if stale_dropped else None
    # Drop oldest first: sort by ts ascending (a hand-edited or torn
    # ledger must not break the order). Issue #1122: the sweep NEVER
    # empties the conv-bin set - the newest entry always survives, even
    # when one bin alone exceeds the ceiling. Without the guard the
    # first honest recount over a fat bin drops it AND keeps walking
    # (each zero-cost drop does not reduce total below the ceiling the
    # loop is chasing), wiping every older conv bin in one pass: the
    # full re-prefill regression #963 exists to prevent.
    ordered = sorted(convs, key=lambda b: b.get("ts") or 0)
    dropped: list[str] = []
    for b in ordered[:-1]:
        if total <= max_bytes:
            break
        total -= int(b.get("n_written") or 0)
        dropped.append(b["file"])
    if not dropped:
        # The keep-newest guard fired: nothing may be dropped (a single
        # over-ceiling bin, or all-zero byte counts). Report no-op so the
        # caller does not rewrite the ledger.
        return None
    updated = ledger
    for name in dropped:
        updated = _drop_bin(updated, name) or updated
    return updated


# ---------------------------------------------------------------------------
# Router probes (return None / raise _Degraded on any doubt)
# ---------------------------------------------------------------------------


class _Degraded(Exception):
    """Any condition where the only safe move is to skip the cache."""


def _router_base(api_base: str) -> str:
    # http://host:8080/v1 -> http://host:8080 (the router's own surface)
    return api_base.rstrip("/").removesuffix("/v1")


def _auth(api_key: str | None) -> dict:
    """The bearer header for the router's API key (same shape as the
    model client's chat calls). The router surface (/v1/models, /slots)
    enforces the provider's api_key like the chat endpoint does - a
    keyless probe 401s and the whole module silently degrades off
    (live shape: the gate's every probe answering "HTTP 401 for
    /v1/models" while chat kept working, because only the chat path
    attached the key). Empty/absent key = no header (the pre-key
    router shape keeps working)."""
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def _get_json(base: str, path: str, timeout: float,
                    api_key: str | None = None):
    import httpx as _hx

    async with _hx.AsyncClient() as client:
        r = await client.get(base + path, timeout=timeout,
                             headers=_auth(api_key))
    if r.status_code != 200:
        raise _Degraded(f"HTTP {r.status_code} for {path}")
    return r.json()


async def _post_action(base: str, id_slot: int, action: str, model: str,
                       filename: str = "", api_key: str | None = None) -> dict:
    import httpx as _hx

    async with _hx.AsyncClient() as client:
        r = await client.post(
            f"{base}/slots/{id_slot}?action={action}",
            json={"model": model, "filename": filename},
            timeout=30.0,
            headers=_auth(api_key),
        )
    if r.status_code != 200:
        raise _Degraded(f"HTTP {r.status_code} for {action}")
    data = r.json()
    if not isinstance(data, dict):
        raise _Degraded(f"unexpected {action} payload")
    return data


async def _probe(api_base: str, preset: str, api_key: str | None = None,
                 conversation_id: int | None = None):
    """One probe round: /v1/models + /slots, with the unloaded-model
    hang avoidance (issue #557 item 4). ``conversation_id`` threads the
    #1305 pin into the slot selection (see ``_probe_pin``)."""
    # The ROUTER surface, not the OpenAI-style api_base: /v1/models and
    # /slots live at the root, so an api_base of http://host:8080/v1 must
    # not be prepended again (round-3 review: the doubled /v1/v1/ prefix
    # 404s and silently disables the whole module).
    base = _router_base(api_base)
    try:
        models = await _get_json(base, "/v1/models", 5.0, api_key=api_key)
    except _Degraded:
        raise
    except Exception as e:  # noqa: BLE001
        # Log the exception TYPE only: a transport that rejects the
        # request headers embeds the rejected value - potentially the
        # provider's api_key - in the exception message, and gate()
        # logs the _Degraded text at warning level (#1278 review).
        raise _Degraded(f"models probe failed: {type(e).__name__}") from e
    entry = next(
        (
            m
            for m in (models.get("data") or [])
            if isinstance(m, dict) and m.get("id") == preset
        ),
        None,
    )
    if entry is None:
        return None
    status = entry.get("status") or {}
    if status.get("value") not in (None, "loaded"):
        # Do NOT touch /slots here: on this router it hangs instead of
        # erroring, and the caller would rather proceed ungated.
        # Issue #1304: a status-LESS entry (no "status" key at all - the
        # router's flat OpenAI-style /v1/models shape) is NOT "unloaded":
        # value is None, and the pre-fix ``!= "loaded"`` test rejected
        # every turn of a status-less router, silently switching the whole
        # module off (chat kept working - different code path - so nothing
        # looked broken). A missing status carries no load information, so
        # the /slots snapshot below is the load evidence: slots present
        # means loaded; an empty snapshot degrades exactly as before.
        log.info("slotcache: %s not loaded (%s), skipping cache", preset, status.get("value"))
        return None
    try:
        snapshot = await _get_json(
            base, f"/slots?model={preset}", 3.0, api_key=api_key
        )
    except Exception as e:  # noqa: BLE001
        # Type only, same key-leak reason as the /v1/models probe.
        raise _Degraded(f"slots probe failed: {type(e).__name__}") from e
    if not isinstance(snapshot, list) or not snapshot:
        return None
    slots = [s for s in snapshot if isinstance(s, dict)]
    if not slots:
        return None
    return _probe_pin(
        api_base, preset, entry, slots, conversation_id, api_key=api_key,
    )


def _probe_pin(
    api_base: str, preset: str, entry: dict, slots: list,
    conversation_id: int | None, api_key: str | None = None,
):
    """Resolve the probe's slot selection (#1148, #1305).

    The full snapshot rides along: callers that target an explicit
    slot need to verify that slot against the SAME observation
    (#1148 review round 2 - _record_post_task).
    # #1148: the conversation's slot, not snapshot[0]. On a --parallel 2
    # child /slots returns every slot and the router parks requests
    # wherever it likes (the small aux completions land on slot 0, the
    # conversation elsewhere), so the action sites must target the slot
    # the conversation owns - tracked in-process, biggest-desk when the
    # memory is dead. The returned slot is also what the probe-based
    # paths read (id_task for the hot-check, n_prompt_tokens for the
    # growth-gate), so it must be the conversation's slot, not slot 0.
    # The memory's trust boundary is the CURRENT child's boot
    # fingerprint: a child swap invalidates it (biggest-desk instead).
    # #1305: the ledger's pin sits between the two - after the
    # in-process memory, before biggest-desk. The memory is SHARED per
    # (api_base, preset): it names the desk the LAST action touched,
    # which may be a SIBLING conversation's desk. It outranks the pin
    # only when it belongs to THIS conversation (conversation match);
    # otherwise the selection falls to the pin, so a sibling's memory
    # can never drag this conversation onto - and re-pin it on - a
    # stranger's desk (#1305 review)."""
    state = _SLOT_STATE.get(_state_key(api_base, preset))
    if (
        state is not None
        and conversation_id is not None
        and state.get("conversation_id") != conversation_id
    ):
        state = None
    slot = _select_slot(
        slots,
        state,
        boot_fingerprint(entry),
        pin=(
            _read_pin(api_base, preset, conversation_id)
            if conversation_id is not None else None
        ),
    )
    if slot is None:
        # Every slot of the child is mid-task: probing now would read a
        # moving target. Degrade exactly like the old is_processing bail.
        return None
    return entry, slot, slots


def _select_slot(
    slots: list, state: dict | None, boot_now: str | None = "",
    pin: int | None = None,
) -> dict | None:
    """Pick the slot the conversation owns (#1148, #1305).

    1. The in-process memory (the slot the last save/restore observed)
       while it is valid: the record's boot fingerprint must match the
       CURRENT child (``boot_now`` - a child swap invalidates it) and
       the remembered slot must exist in the snapshot and be idle.
    2. The HARD PIN (#1305): the ledger's slot pin for this
       conversation, trusted while the router's slot count is unchanged
       and the pinned desk exists and is idle. The pin outranks the
       biggest-desk heuristic - the heuristic is a guess and can land
       on a sibling's desk; the pin is the conversation's own address.
       Occupied-pin policy: an idle check, NOT an eviction - a busy pin
       desk is left alone (its sibling's completion is in flight) and
       the selection degrades to the biggest idle desk, exactly like a
       missing pin. Evicting a sibling's mid-flight state is
       destructive and never happens silently (#1305 spec).
    3. Biggest-desk fallback: the idle slot with the largest
       n_prompt_tokens. The #1148 live shape is the aux leftovers on
       slot 0 (309 tokens) vs the conversation on slot 1 (55936); with
       no other signal, the biggest desk holds the conversation.

    Returns None when every slot is busy (the caller degrades)."""
    idle = [s for s in slots if not s.get("is_processing")]
    if not idle:
        return None
    if (
        state
        and boot_now
        and state.get("boot") == boot_now
        and state.get("slot") is not None
    ):
        for s in idle:
            if s.get("id") == state.get("slot"):
                return s
    if pin is not None:
        for s in idle:
            if s.get("id") == pin:
                return s
    def _nprompt(s):
        try:
            return int(s.get("n_prompt_tokens") or 0)
        except (TypeError, ValueError):
            return 0
    return max(idle, key=_nprompt)


async def _slot_action(
    api_base: str, preset: str, id_slot: int, action: str, filename: str = "",
    api_key: str | None = None, conversation_id: int | None = None,
) -> dict:
    """POST a slot action at the TARGETED slot (#1148) and remember the
    conversation's slot on success: every save/restore observation
    re-anchors the in-process memory (and the post-task id_task record
    _record_post_task writes right after carries the same slot).

    ``conversation_id`` (#1305) also BANKS the pin: the successful
    action's slot becomes the conversation's ledger pin, so the next
    gate - even after a backend restart - restores onto the same desk."""
    data = await _post_action(
        _router_base(api_base), id_slot, action, preset, filename=filename,
        api_key=api_key,
    )
    if conversation_id is not None:
        _bank_pin(api_base, preset, conversation_id, id_slot)
    key = _state_key(api_base, preset)
    prev = _SLOT_STATE.get(key) or {}
    if prev.get("boot") is not None:
        # Only while the same child is alive (the boot fingerprint is
        # the trust boundary; a changed child invalidates the memory
        # anyway). The boot rides along untouched.
        _SLOT_STATE[key] = dict(prev, slot=id_slot)
    else:
        # No record yet (a fresh worker's first action): anchor the
        # slot under the CURRENT child's fingerprint so the next probe
        # trusts it. The next _record_post_task replaces this with the
        # full record (boot + id_task + prompt_key + slot).
        try:
            models = await _get_json(
                _router_base(api_base), "/v1/models", 5.0, api_key=api_key
            )
        except Exception:  # noqa: BLE001 - no anchor without a probe
            return data
        entry = next(
            (
                m
                for m in (models.get("data") or [])
                if isinstance(m, dict) and m.get("id") == preset
            ),
            None,
        )
        if entry is None:
            return data
        _SLOT_STATE[key] = {"boot": boot_fingerprint(entry), "slot": id_slot}
    return data


async def _preset_not_loaded(api_base: str, preset: str,
                             api_key: str | None = None) -> bool:
    """True only when the router is up and lists the preset with an
    explicit not-loaded status (live-verified vocabulary: "unloaded").
    Any other doubt (HTTP error, absent entry, bad payload) is False -
    the caller degrades exactly as before."""
    base = _router_base(api_base)
    try:
        models = await _get_json(base, "/v1/models", 5.0, api_key=api_key)
    except Exception:  # noqa: BLE001 - any doubt degrades
        return False
    if not isinstance(models, dict):
        return False
    for m in models.get("data", []):
        if isinstance(m, dict) and m.get("id") == preset:
            status = m.get("status") or {}
            return status.get("value") not in (None, "loaded")
    return False


def boot_fingerprint(models_entry: dict) -> str | None:
    """Child identity: hash of the spawn args from /v1/models status - the
    only per-child signal the router exposes (no pid; issue #557 item 7).
    Weak in isolation (cold presets carry template args), but we only
    fingerprint LOADED children, whose args include the real spawned port;
    combined with id_task equality and a conservative default it is the
    best available restart signal.

    Issue #1304: a status-LESS entry (the router's flat OpenAI-style
    /v1/models shape - no "status" key, so no args) has NO child identity
    to fingerprint. The old ``or []`` fallback hashed the empty list to a
    constant: every status-less router shared one "boot", so an in-process
    slot memory anchored under it survived a real child swap (the swap
    guard - boot equality - could never fire), and pre-#1304 ledger
    entries banked under a REAL fingerprint never matched it (the
    conversation looked permanently cold). ``None`` is the honest answer:
    callers treat it as "no identity signal" - the in-process memory is
    not trusted across it, ledger entries under a real fingerprint do not
    match it, and the child-swap re-reads never launder (a constant never
    mismatches, and None never equals one). The trust boundary degrades to
    the observations themselves (id_task equality, biggest-desk), which is
    the conservative direction the module was built on."""
    status = models_entry.get("status")
    if not isinstance(status, dict):
        return None
    args = status.get("args")
    if args is None:
        return None
    return hash10(json.dumps(args))


# ---------------------------------------------------------------------------
# Decision core (pure - unit-testable without HTTP)
# ---------------------------------------------------------------------------


def _record_slot(ledger: dict, conversation_id: int, boot: str | None):
    """The desk the last #971 post-task record pinned for THIS
    conversation under the CURRENT child, or None when no record
    exists. The record is the only corroboration available when the
    gate has no remembered slot (round 7): it names where the
    conversation's last checkpoint landed, from an observation made
    AFTER aux traffic, so it is evidence about the desk - never about
    where a NEW bootstrap prefill landed. The boot filter is the
    child-swap guard: a record under another child's fingerprint
    names a desk that no longer exists.

    Round 8: returns (slot, id_task_at_save, prompt_key) so callers
    can require the anchor to be UNDISTURBED and tied to THIS prompt
    head - a record whose id_task moved across the call names a desk a
    sibling request touched during the interval, and a record banked
    under a DIFFERENT prompt head (a previous tool set) names where a
    PREVIOUS save targeted, never where THIS bootstrap landed.

    Round 9 (#1148 review): the record is the #971 post-task
    fingerprint - it names the desk the conversation's LAST save or
    restore targeted, nothing more. A record with the CURRENT prompt
    key can still name a desk a sibling request moved during the
    interval (the bootstrap's equal-size landing elsewhere leaves no
    footprint), so callers must never treat the tie alone as landing
    evidence: the anchor's desk must also be unmoved across the
    interval before the record corroborates a save.

    Round 13: returns a 4th value, the record's OWN bank time (ts) -
    the anchor's age, for callers that need to know whether the record
    predates the window they are attributing."""
    best = None
    # Round 8: the desk record lives in the ledger's "records" section
    # (a conversation's LAST desk, never a bin) - the bins list stays
    # pure real checkpoints, so a desk record can never resurrect a
    # dropped/junk bin entry. Pre-round-8 records (kind=turn entries
    # carrying slot_target) are still read as a fallback.
    rec = (ledger.get("records") or {}).get(str(conversation_id))
    if isinstance(rec, dict) and rec.get("boot") == boot:
        slot_target = rec.get("slot_target")
        if slot_target is not None:
            return (
                slot_target, rec.get("id_task_at_save"),
                rec.get("prompt_key"), rec.get("ts"),
            )
    for entry in ledger.get("bins") or []:
        if entry.get("kind") != "turn":
            continue
        if entry.get("conversation_id") != conversation_id:
            continue
        slot_target = entry.get("slot_target")
        if slot_target is None:
            continue
        if entry.get("boot") != boot:
            continue
        if best is None or int(entry.get("ts") or 0) > int(best[0]):
            best = (
                entry.get("ts"), slot_target,
                entry.get("id_task_at_save"), entry.get("prompt_key"),
                entry.get("ts"),
            )
    return (best[1], best[2], best[3], best[4]) if best else (
        None, None, None, None
    )


def decide(
    slot: dict | None,
    recorded: dict | None,
    boot_now: str | None,
    ledger: dict,
    conversation_id: int,
    is_new_conversation: bool,
    base_name: str,
    history: list | None = None,
) -> dict:
    """Pure gate decision: what should happen before this turn's first
    model call.

    Returns {"action": "skip"|"restore"|"bootstrap", "bin": str|None,
    "reason": str}.
    HOT = same child (boot fingerprint) AND id_task unchanged since the
    recorded post-save observation AND that observation was for THIS
    conversation under the CURRENT prompt head (prompt_key) AND the turn
    continues an existing conversation. A new conversation is never "hot"
    (its prefix has no shared tail to protect beyond the BASE) and
    restores the BASE bin when one exists, or asks for a bootstrap when
    the persona has none. An existing conversation restores its own
    conv bin, falling back to the BASE (issue #963: that is what keeps
    multi-chat prefill low - the conv bin holds the conversation's
    accumulated history, the BASE does not).

    Issue #1179: ``history`` is the REPLAYED conversation (loop's
    load_history() output - the same bytes the server would re-prefill).
    A conv bin is a restore candidate only when its ledger entry's
    recorded chain hash still matches the current replay's prefix
    (chain_matches): hash on save AND on load. A mismatch (a compaction
    fold, any non-append history rewrite) or an UNVERIFIABLE entry
    (pre-#1179 save, no keyable history) degrades to the BASE - never a
    conv restore. The BASE is always a valid prefix; the conv bin is
    only provably one after the chain check.

    Issue #1304: ``boot_now`` may be None (a status-less router carries
    no child identity). A record banked under a real fingerprint never
    matches None, so the hot path simply never fires on a status-less
    router - the conservative direction (the conversation restores its
    bin or the BASE instead of trusting a stale hot-check).
    """
    if slot is None:
        return {"action": "skip", "bin": None, "reason": "no-slot-info"}
    id_task = slot.get("id_task")
    if (
        recorded
        and boot_now is not None
        and recorded.get("boot") == boot_now
        and recorded.get("conversation_id") == conversation_id
        and recorded.get("prompt_key") == base_name
        and recorded.get("id_task") is not None
        and id_task is not None
        and int(recorded["id_task"]) == int(id_task)
        and not is_new_conversation
    ):
        return {"action": "skip", "bin": None, "reason": "hot"}
    base_entry = _bin_entry(ledger, base_name)
    if is_new_conversation:
        if base_entry:
            # (Round 8: the round-7 restore-time receipt check is
            # RETIRED. Comparing a save-time receipt against the desk
            # at restore time failed legitimate checkpoints for free -
            # the desk legitimately moves between saves (the turn's own
            # traffic, a warm-up), and a receipt on an OLD bin named a
            # desk state the CURRENT turn never promised. The receipt's
            # real consumer is POST-SAVE: a verification read right
            # after the save POST proves what the save WROTE - the
            # bot's own round-7 objection ("a pre-save receipt does
            # not establish what the save wrote") - and a bin that
            # passed that check is trusted at restore like any other.)
            # Round 10 (CodeRabbit #1447): trusted means VERIFIED - an
            # entry without the post-save receipt (a pre-redesign legacy
            # bin) is never a restore candidate; bootstrap re-banks one.
            if _base_entry_verified(base_entry):
                return {
                    "action": "restore",
                    "bin": base_name,
                    "reason": "seed",
                }
        return {"action": "bootstrap", "bin": base_name, "reason": "need-base"}
    # A conv bin is only eligible while its prompt head still matches
    # (issue #557 review round 1): a bin baked under an old system prompt
    # must never be restored under a rebuilt one.
    conv_entry = _bin_entry(ledger, conv_bin_name(conversation_id))
    if conv_entry and conv_entry.get("prompt_key") == base_name:
        # #1148 sanity check: a conv bin banked at the BASE's token size
        # is the hardcoding bug's signature (the saved slot held the aux
        # prefill's leftovers, not the conversation). It restores as
        # junk, so it is never a restore candidate - fall through to the
        # BASE. The soft half (far below the conversation's last-known
        # size, review round 2) uses the slot's observed n_prompt_tokens
        # - the conversation's real size while the slot holds it.
        base_entry_tokens = int(base_entry.get("n_tokens") or 0) if base_entry else 0
        reason = _conv_bin_rejected(
            int(conv_entry.get("n_tokens") or 0),
            base_entry_tokens,
            _n_obs(slot),
        )
        if reason:
            log.info(
                "slotcache: conv bin %s %s - treating it as junk, not "
                "restoring it (#1148)",
                conv_entry.get("file"), reason,
            )
        else:
            # Issue #1179: the chain check - content-verify the bin
            # against the CURRENT replay before restoring it. None
            # (unverifiable: a pre-#1179 entry, or a save that recorded
            # no chain) and False (definite mismatch: a fold, a
            # watermark change, any non-append rewrite) both fall back
            # to the BASE - a checkpoint whose covered prefix cannot be
            # proven is a cache miss, and the BASE restore is always a
            # valid prefix.
            verdict = chain_matches(conv_entry, history)
            if verdict is True:
                return {
                    "action": "restore",
                    "bin": conv_entry.get("file"),
                    "reason": "conv-bin",
                }
            log.info(
                "slotcache: conv bin %s not restored - %s (#1179); "
                "falling back to the BASE",
                conv_entry.get("file"),
                "no recorded chain to verify against"
                if verdict is None
                else "its recorded chain no longer matches the replayed "
                "history",
            )
    if _base_entry_verified(base_entry):
        # (Round 8: the base-fallback receipt check is retired with the
        # seed one - see the is_new_conversation branch above.)
        # Round 10 (CodeRabbit #1447): ...and the fallback candidate is
        # the VERIFIED BASE only - ledger membership alone does not
        # verify a legacy entry; an unverifiable BASE falls through to
        # the bootstrap below instead.
        return {
            "action": "restore",
            "bin": base_name,
            "reason": "base-fallback",
        }
    # No checkpoint of any kind: bootstrapping the persona BASE also warms
    # this slot for the turn (the aux prefill replaces whatever stale
    # content the slot holds - its [system] prefix survives either way).
    return {"action": "bootstrap", "bin": base_name, "reason": "need-base"}


# ---------------------------------------------------------------------------
# Public API (called from loop.py)
# ---------------------------------------------------------------------------


def resolve_preset(cfg: dict) -> str | None:
    """The exact preset id the ROUTER knows (its /slots rejects anything
    else - the stored chat id can be an alias form; issue #557 item 9).
    Hard gate: llama.cpp's conventional port. Hosted providers never
    match, and the whole module is a no-op for them."""
    base = (cfg.get("api_base") or "").rstrip("/")
    model = cfg.get("model") or ""
    if not base or not model:
        return None
    host = base.split("//", 1)[-1]
    if not (host.endswith(":8080") or ":8080/" in base):
        return None
    return model


def cached_tokens(usage: dict | None) -> int | None:
    """Cached-prefix token count from an OpenAI-style usage blob.
    llama.cpp fills prompt_tokens_details.cached_tokens (verified live on
    blocking and streamed responses)."""
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("cached_tokens"), (int, float)):
        return int(details["cached_tokens"])
    return None


async def gate(
    model: str = "",
    effort: str | None = "",
    conversation_id: int = 0,
    is_new_conversation: bool = False,
    system_prompt: str = "",
    tools: list | None = None,
    cancel_ev: asyncio.Event | None = None,
    history: list | None = None,
) -> None:
    """Turn-start probe/restore/bootstrap. Best-effort by contract: never
    raises; any degrade means the turn follows exactly as without this
    module. Must only be called BEFORE the turn's first model call (never
    mid-run). cancel_ev (when given) aborts a BASE bootstrap mid-prefill
    the moment the user hits Stop.

    tools: REQUIRED to be the same list the turn's real calls will send.
    The chat template renders the tools block at the HEAD of the prompt
    (live-diagnosed 2026-10-25: a tools-less aux prefill banks a prompt
    whose first tokens differ from any real call's - restored/prefilled
    sys content then matched ~0 tokens and every new conversation paid
    full prefill; a controlled probe showed identical system text
    matching 1181/1192 tokens tool-less and 0/1448 with tools). It also
    keys the BASE bin name, so a bin banked under one tool set is never
    restored under another. None degrades to no caching, never to a
    tools-less bank.

    history: the REPLAYED conversation (loop's load_history() output -
    post-compaction-fold, post-image-prune), for the conv-bin chain
    check (#1179). None disables the check: conv entries become
    unverifiable and the gate falls back to the BASE (the conservative
    direction)."""
    if tools is None:
        log.warning(
            "slotcache: gate without tools - refusing to bank a "
            "tool-less BASE (round-6); turn proceeds uncached",
        )
        return
    try:
        await _gate_inner(
            model, effort, conversation_id, is_new_conversation, system_prompt,
            tools, cancel_ev, history,
        )
    except Exception as e:  # noqa: BLE001 - degrade silently, always
        log.warning("slotcache: gate degraded: %s", e)


async def _gate_inner(
    model: str,
    effort: str | None,
    conversation_id: int,
    is_new_conversation: bool,
    system_prompt: str,
    tools: list | None = None,
    cancel_ev: asyncio.Event | None = None,
    history: list | None = None,
) -> None:
    from backend.agent import model_client
    from backend.agent.config import load_config

    cfg = model_client._resolve_call_cfg(dict(load_config()), model, effort)
    preset = resolve_preset(cfg)
    if not preset or not system_prompt:
        return
    api_base = cfg["api_base"].rstrip("/")
    api_key = cfg.get("api_key") or ""
    key = _state_key(api_base, preset)
    lock = slot_lock(api_base, preset)
    if lock.locked():
        # Another caller (sibling chat) is mid-probe/restore on this
        # model. Rather than queue (and rather than disturb), proceed
        # ungated: the server still prefix-matches whatever it holds.
        log.info("slotcache: %s gate busy, proceeding ungated", preset)
        return
    async with lock:
        probed = await _probe(
            api_base, preset, api_key=api_key, conversation_id=conversation_id,
        )
        base_name = base_bin_name(api_base, preset, system_prompt, tools)
        if probed is None:
            # A router restart / idle-unload leaves the preset unloaded
            # while the bins stay on disk. Degrading here made every
            # first turn after a restart pay load + FULL prefill with the
            # cache sitting unused (live-diagnosed 2026-10-25). When the
            # router is merely between loads, warm the child with a tiny
            # aux prefill (llama-swap spawns on demand) and proceed into
            # the normal decision.
            if not (await _preset_not_loaded(api_base, preset, api_key=api_key)):
                return
            ledger = read_ledger(api_base, preset)
            warm_bin = _warm_candidate(
                ledger, conversation_id, is_new_conversation, base_name,
                history=history,
            )
            if warm_bin is None:
                # Issue #699: no bin worth restoring (first-ever turn on
                # the persona, or bins wiped). Skipping here made the
                # turn's OWN call pay the full head prefill (~11.5k
                # tokens / ~90 s live) while banking nothing - and the
                # the turn then pays it all again, so the
                # NEXT cold start paid it all again. The autoload fires
                # on the turn's real call either way, so warm the child
                # now and let the bootstrap branch below bank the BASE
                # from that same load.
                log.info(
                    "slotcache: %s not loaded, no bins to restore; "
                    "warming to bootstrap the BASE",
                    preset,
                )
            else:
                log.info(
                    "slotcache: %s not loaded, warming to restore %s",
                    preset, warm_bin,
                )
            try:
                from backend.agent.loop import _race_model_call

                call = asyncio.create_task(
                    model_client.chat(
                        # Minimal warm prompt: the goal is the LOAD, not a
                        # cacheable prefix. Deliberately TOOL-LESS:
                        # whatever this call prefills is discarded - by
                        # the restore below when a bin was restored
                        # (round-6b live verify 2026-10-26: with tools
                        # riding along the "warm-up" prefilled 5,204
                        # tokens / ~44 s before restoring a bin it then
                        # matched in 15 tokens), or by the aux bootstrap
                        # prefill's own [system] head (erase-then-restore
                        # semantics, ROUND6). Only the AUX BOOTSTRAP
                        # below needs the turn's tools: what IT prefills
                        # gets saved.
                        messages=[{"role": "user", "content": "."}],
                        tools=None,
                        stream=False,
                        model=model,
                        effort=effort,
                        max_tokens=1,
                    )
                )
                await _race_model_call(call, cancel_ev)
            except model_client.ModelCancelled:
                log.info("slotcache: warm-up cancelled")
                return
            except Exception as e:  # noqa: BLE001 - degrade, never raise
                log.warning("slotcache: warm-up failed: %s", e)
                return
            probed = await _probe(
                api_base, preset, api_key=api_key,
                conversation_id=conversation_id,
            )
            if probed is None:
                return
        models_entry, slot, _slots_snapshot = probed
        boot = boot_fingerprint(models_entry)
        ledger = read_ledger(api_base, preset)
        decision = decide(
            slot,
            _SLOT_STATE.get(key),
            boot,
            ledger,
            conversation_id,
            is_new_conversation,
            base_name,
            history=history,
        )
        restore_failed = False  # every candidate stale -> bootstrap below
        if decision["action"] == "restore":
            # ROUND6: a restore onto a slot holding ANY prior content
            # (warm-up prefill, previous conversation) silently poisons
            # the server's prefix matcher - restored tokens match 0 and
            # the turn re-prefills everything (live-verified 2026-10-25:
            # erase-then-restore -> 7580/7597 cached, 1 s; restore over
            # prior content -> 0/7591 cached, ~70 s). Erase first: the
            # bin we restore is the full content the slot needs.
            # #1148: erase the TARGETED slot (the conversation's), not
            # slot 0 - erasing an aux leftover's slot does nothing for
            # the bin about to be restored.
            target_slot = slot.get("id")
            try:
                await _post_action(
                    _router_base(api_base), target_slot, "erase", preset,
                    api_key=api_key,
                )
            except (_Degraded, httpx.HTTPError) as e:
                log.warning("slotcache: pre-restore erase failed: %s", e)
            # ROUND6C (2026-10-26): a failed restore is a STALE LEDGER
            # ENTRY - the ledger and the router's bin directory genuinely
            # diverge (user deleted the files, tmpfs wiped, bin from a
            # dead child). Dropping the entry is necessary but not
            # sufficient: returning here left the persona permanently
            # bankless (every new conversation retried the same dead
            # restore, nothing bootstrapped, and the flush skipped the
            # conv save - live: "no bins EVER, full prefill"). So each
            # failed restore drops its entry, tries the next candidate
            # (a stale CONV bin falls back to the persona BASE - cheaper
            # than a bootstrap prefill), and only when every candidate is
            # stale does the turn fall through to the bootstrap branch,
            # which prefills + saves a fresh BASE this same turn.
            candidates = [decision["bin"]]
            # Review round 7→9 (CodeRabbit #1447): the fallback
            # candidate here is the persona BASE - the same bin the
            # round-7 objection covers. A ledgered BASE only exists
            # when its save's POST-SAVE verification read confirmed
            # the desk (revalidation state held + EXACTLY the save's
            # own +1 bump + the attributed size). Round 10
            # (CodeRabbit #1447): a pre-redesign entry (no attrib
            # block) is NOT a candidate either - the membership test
            # below requires the verified receipt, so the bot's
            # demanded "failed conv-bin fallback with an unverified
            # BASE" cannot reach a restore candidate. Round 10 (CodeRabbit #1447): the
            # membership test is now the VERIFICATION test - only a
            # receipt-carrying (post-save-verified) entry joins the
            # candidate list; a legacy entry without attrib is never a
            # fallback candidate.
            if decision["bin"] != base_name and _base_entry_verified(
                _bin_entry(ledger, base_name)
            ):
                candidates.append(base_name)
            restored = None
            for cand in candidates:
                try:
                    # #1148: restore onto the conversation's slot.
                    # #1305: the restore target IS the pin - banking it
                    # keeps the desk stable across restarts.
                    await _slot_action(
                        api_base, preset, target_slot, "restore",
                        filename=cand, api_key=api_key,
                        conversation_id=conversation_id,
                    )
                    restored = cand
                    break
                except (_Degraded, httpx.HTTPError) as e:
                    log.warning("slotcache: restore %s failed: %s", cand, e)
                    # Issue #1349 review: the STRICT read - a failed
                    # read (None) skips the drop, because persisting
                    # from it would REPLACE the on-disk ledger.
                    fresh = _read_ledger_strict(api_base, preset)
                    if fresh is not None:
                        dropped = _drop_bin(fresh, cand)
                        if dropped is not None:
                            _write_ledger(api_base, preset, dropped)
                            log.info(
                                "slotcache: dropped stale bin %s from "
                                "ledger", cand,
                            )
            if restored is None:
                restore_failed = True
                log.info(
                    "slotcache: all restore candidates stale; "
                    "bootstrapping a fresh BASE",
                )
            else:
                # Record the post-restore observation: saves/restores bump
                # id_task themselves, so the recorded value must be read
                # back afterwards.
                recorded = await _record_post_task(
                    api_base, preset, conversation_id, base_name,
                    slot_target=target_slot, api_key=api_key,
                )
                log.info(
                    "slotcache: conv %s restored %s (%s)%s",
                    conversation_id,
                    restored,
                    decision["reason"],
                    f" id_task={recorded['id_task']}" if recorded else "",
                )
                return
        if decision["action"] == "bootstrap" or restore_failed:
            # Persona BASE missing: bank the system prompt NOW, at the
            # start of the first message that needs it - independent of
            # whether this run ever finishes (issue #557 spec: the BASE
            # exists once prefill is done, crash/Stop notwithstanding).
            if len(system_prompt or "") < BASE_MIN_SYSTEM_CHARS:
                _SLOT_STATE[key] = {
                    "boot": boot,
                    "conversation_id": conversation_id,
                    "id_task": slot.get("id_task"),
                    "prompt_key": None,
                    # #1148: the probe selected this desk; keep it.
                    "slot": slot.get("id"),
                }
                return
            # Review round 4 (CodeRabbit #1447): the window's OPENING
            # observation - the snapshot read right BEFORE the aux
            # prefill runs (the only model call this window's process
            # issues under the slot lock). The status-less pin
            # attribution below requires the pinned desk's task id to
            # sit ABOVE this opening value at the post-probe: a sibling
            # tick that landed before the window opened is baked into
            # the opening value and cannot masquerade as the prefill's
            # landing evidence.
            _pre_call_tasks = {
                s.get("id"): s.get("id_task") for s in _slots_snapshot
            }
            # The landing probe's snapshot (round 5): read right after
            # the aux prefill below, inside this window's slot lock.
            # None when the read failed - the pin attribution then has
            # no landing evidence and skips the save (conservative).
            _landing_slots = None
            try:
                # Aux prefill of EXACTLY the system prompt. The chat
                # template renders it byte-identically to a real call's
                # head, so the saved BASE prefix-matches every future
                # conversation on this persona; at worst a divergence past
                # the system block is re-prefilled by the server's normal
                # prefix matching.
                from backend.agent.loop import _race_model_call

                # max_tokens=1 bounds generation (a reasoning model could
                # otherwise think for a long while under the slot lock -
                # round-3 review); the PREFILL is what banks the BASE and
                # it completes before any generation regardless. Raced
                # against the turn's cancel event: Stop wins immediately
                # and tears the request down (issue #389 semantics).
                # The aux list needs a user turn: strict --jinja chat
                # templates 500 on system-only input ("No user query
                # found in messages." - live-verified on the reap50
                # preset). A one-char user turn satisfies the template;
                # at restore time the server's prefix match consumes the
                # system block and discards the fake turn tail, re-
                # prefilling from the real user text onward.
                call = asyncio.create_task(
                    model_client.chat(
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": "."},
                        ],
                        # The template renders the tools block at the HEAD
                        # of the prompt (round-6 live diagnosis): the aux
                        # prefill MUST carry the same tools the turn's real
                        # calls will, or the banked BASE shares ~no prefix
                        # with them and every new conversation re-prefills
                        # from token 0 - the exact bug this module exists
                        # to prevent.
                        tools=tools,
                        stream=False,
                        model=model,
                        effort=effort,
                        max_tokens=1,
                    )
                )
                await _race_model_call(call, cancel_ev)
                # Review round 5 (CodeRabbit #1447): the window's
                # LANDING PROBE - the one observation that separates
                # the bootstrap's own completion from a sibling's. The
                # aux prefill is the only model call THIS window's
                # process issues under the slot lock, so a /slots read
                # taken right after it shows the window's own landing
                # (size footprint + task advance) BEFORE any sibling's
                # post-prefill completion can land. The status-less
                # attribution below requires the pinned desk to hold
                # THIS snapshot's footprint: a sibling that finishes on
                # the pinned desk AFTER the prefill ticks the desk past
                # the landing probe's observation, and the cumulative
                # post-probe snapshot no longer matches it - the save
                # is skipped instead of photographing the sibling's
                # state as BASE. A failed read carries no evidence:
                # _landing_slots stays None and the guard skips (the
                # conservative direction - a missing BASE costs one
                # prefill, a wrong BASE costs every later conversation).
                _landing_slots = None
                try:
                    _landing_snapshot = await _get_json(
                        _router_base(api_base), f"/slots?model={preset}",
                        3.0, api_key=api_key,
                    )
                    if isinstance(_landing_snapshot, list):
                        _landing_slots = [
                            s for s in _landing_snapshot if isinstance(s, dict)
                        ] or None
                except Exception:  # noqa: BLE001 - no landing evidence
                    _landing_slots = None
            except model_client.ModelCancelled:
                log.info("slotcache: base bootstrap %s cancelled", base_name)
                return
            except Exception as e:  # noqa: BLE001 - degrade, never raise
                # Bootstrap degraded - but the probe SUCCEEDED, so record
                # the observation anyway: the turn-end flush must still
                # checkpoint this conversation (a failed BASE bootstrap
                # used to silently disable the conv save too - live
                # diagnosis 2026-10-25: zero bins ever landed).
                _SLOT_STATE[key] = {
                    "boot": boot,
                    "conversation_id": conversation_id,
                    "id_task": slot.get("id_task"),
                    "prompt_key": None,
                    # #1148: the probe selected this desk; keep it.
                    "slot": slot.get("id"),
                }
                log.warning(
                    "slotcache: base prefill %s failed: %s", base_name, e
                )
                return
            # #1148 review rounds 2/3: the aux prefill ran under the
            # router's placement - it is NOT guaranteed to have landed
            # on the slot the pre-call probe selected. Observe where it
            # actually parked BEFORE saving, from ATTRIBUTABLE evidence
            # only. The re-probe's own selection proves nothing about a
            # small prefill's landing: biggest-desk names the untouched
            # big desk, not the desk a small prefill landed on (round
            # 3). Two observations carry evidence:
            # - with no memory, the single desk whose size CHANGED to a
            #   size no other desk holds: one prefill cannot have
            #   touched two desks, and a desk that changed into another
            #   desk's size swapped content with it (sibling activity),
            #   never the bootstrap's landing.
            # - the in-process memory alone is NEVER sufficient (round
            #   4): it anchors which desk the conversation owns, not
            #   where THIS prefill landed. With a tracked slot and no
            #   observable change, the only attribution left is the
            #   in-process record the post-task refresh keeps (issue
            #   #971): it pins the conversation's desk AND its id_task
            #   from the LAST observation after aux traffic. The save
            #   may follow it ONLY while that id_task did not move
            #   across the call AND no OTHER desk moved at all
            #   (rounds 5/6): a moved id_task is router/sibling
            #   activity, and a sibling's size change during the same
            #   interval proves only that SOME request ran on that
            #   desk - it carries no evidence of where the bootstrap
            #   landed, so an unchanged tracked anchor is not enough
            #   while a sibling desk moved. Then the observations
            #   cannot say where the prefill landed.
            # When attribution is uncertain or ambiguous, do not guess -
            # skip the BASE save (the next gate bootstraps again; a
            # wrong BASE is worse than a missing one).
            # Round 8: every attribution-skip below records the gate
            # ownership BEFORE returning, so the turn-end flush can
            # still checkpoint this conversation. flush()/refresh()
            # require that record - a bare return used to leave a
            # single-slot conversation with no checkpoint at all, and
            # the next turn bootstrapped the same prefix again (the
            # attribution failing identically on every turn).
            boot_slot = None
            boot_observed = slot  # fallback: the pre-call probe's slot
            post_slots = None
            post_models_entry = None
            # Round 10: the post-probe's OWN fingerprint is compared
            # FIRST, before any /v1/models re-read can overwrite it.
            # None means "the probe carries no usable identity" - that
            # must NOT silently become the ORIGINAL boot fingerprint,
            # or a re-read reporting the old fingerprint would then
            # match and the window would attribute a replacement
            # child's slot observations to the old child.
            post_boot = None
            post_boot_checked = False
            try:
                # #1305: pin-aware like every other probe - the post-probe
                # selects this conversation's desk, not a sibling's.
                post = await _probe(
                    api_base, preset, api_key=api_key,
                    conversation_id=conversation_id,
                )
                if post is not None:
                    post_slots = post[2]
                    boot_observed = post[1]
                    post_models_entry, post_boot = post[0], boot_fingerprint(post[0])
                    post_boot_checked = True
            except (_Degraded, httpx.HTTPError) as e:
                log.warning("slotcache: post-bootstrap probe failed: %s", e)

            def _own_gate() -> None:
                # Same record the plain-skip path publishes further
                # down: the conversation owns this gate, the flush may
                # checkpoint, and the prompt head is NOT extended (only
                # a hot decision extends hotness).
                _SLOT_STATE[key] = {
                    "boot": boot,
                    "conversation_id": conversation_id,
                    "id_task": slot.get("id_task"),
                    "prompt_key": None,
                    "slot": slot.get("id"),
                }

            # Round 15 (finding 2): the PRE-call probe reads /v1/models
            # BEFORE /slots - a child swap BETWEEN those two reads pairs
            # the OLD fingerprint with the NEW child's slot data, and
            # the post-probe comparison below cannot see it (the
            # post-probe reads the new child consistently). The
            # identity of the window's OWN models read is therefore
            # re-checked here: a re-read that reports a DIFFERENT
            # fingerprint than the probe's entry means the window straddles
            # a child swap - the slot observations belong to the other
            # child and the save is dropped.
            # Round 16 (finding 2 follow-up): BOTH identity re-reads
            # must AGREE with the probe's fingerprint. The first
            # re-read can fail or omit the preset; when it does and a
            # later successful read reports the replacement child, the
            # window's slot data (A's models entry, B's slots) would
            # still reach the attribution under the OLD boot - the
            # probe's entry is never re-checked against a later read.
            # A mismatch from EITHER successful re-read drops the
            # window; a failed/absent read carries no identity and
            # never launders (the probe's read stands).
            pre_entry_boot = boot

            async def _reread_boot() -> bool:
                """One /v1/models identity re-read. True when the read
                succeeded and its fingerprint MATCHED the probe's
                (identity corroborated); False when it MISMATCHED (the
                window straddles a child swap - drop). A failed or
                absent-preset read returns True: it carries no
                identity, the probe's read stands, and it can never
                launder a replacement."""
                try:
                    models_re = await _get_json(
                        _router_base(api_base), "/v1/models", 5.0,
                        api_key=api_key,
                    )
                    entry_re = next(
                        (
                            m
                            for m in (models_re.get("data") or [])
                            if isinstance(m, dict) and m.get("id") == preset
                        ),
                        None,
                    )
                    if entry_re is None:
                        return True
                    if boot_fingerprint(entry_re) != pre_entry_boot:
                        log.info(
                            "slotcache: child changed between the pre-call "
                            "models and slots reads - dropping the "
                            "bootstrap observations (#1148)"
                        )
                        return False
                    return True
                except Exception:  # noqa: BLE001 - the probe's read stands when the re-read fails
                    return True

            if not await _reread_boot():
                _own_gate()
                return
            state = _SLOT_STATE.get(key) or {}
            if post_boot_checked and post_boot != boot:
                # The probe's own models entry already proves the
                # replacement - no re-read needed (and a successful
                # re-read reporting the OLD fingerprint must never
                # launder the observations past the comparison).
                log.info(
                    "slotcache: child replaced during the bootstrap - "
                    "dropping the bootstrap observations (#1148)"
                )
                _own_gate()
                return

            # Round 8: a REPLACEMENT child invalidates the whole window.
            # The router can replace the child after the bootstrap
            # prefill; the post-probe then reports the same numeric slot
            # ids under a NEW fingerprint - a size change on such a slot
            # is the replacement's own load, never the prefill's landing
            # (the slot ids are recycled, so "the sole desk that changed"
            # can name a desk the prefill never touched). The
            # post-probe's models entry is the only place the new
            # fingerprint is visible, so the check lives here - the
            # attribution code below only ever sees slot dicts.
            # Round 9: a separate /v1/models re-read can FAIL or omit
            # the preset, and the fallback to the old fingerprint then
            # attributes a replacement child's observations to the old
            # child. The post-probe's OWN models fingerprint (when the
            # probe succeeded) is authoritative and is compared ABOVE,
            # before this re-read can overwrite it. Round 10: the
            # re-read now only FILLS IN the fingerprint when the probe
            # carried no usable entry, and when neither source carries
            # the child's identity the window stays unattributable
            # (post_boot None) and the save is skipped.
            # Round 16 (finding 2 follow-up): this second read is an
            # identity read like the first - a SUCCESSFUL read that
            # reports a different fingerprint than the probe's drops
            # the window too (the first re-read may have failed or
            # omitted the preset, and this read then reports the
            # replacement child while the window still carries the
            # probe's models entry). It still only FILLS IN post_boot
            # when the probe carried no usable entry (round 10) - a
            # re-read can never overwrite the probe's observed
            # fingerprint.
            try:
                models_resp = await _get_json(
                    _router_base(api_base), "/v1/models", 5.0,
                    api_key=api_key,
                )
                post_entry = next(
                    (
                        m
                        for m in (models_resp.get("data") or [])
                        if isinstance(m, dict) and m.get("id") == preset
                    ),
                    None,
                )
                if post_entry is not None:
                    re_boot2 = boot_fingerprint(post_entry)
                    if re_boot2 != pre_entry_boot:
                        log.info(
                            "slotcache: child changed between the pre-call "
                            "models and slots reads (second re-read) - "
                            "dropping the bootstrap observations (#1148)"
                        )
                        _own_gate()
                        return
                    if post_boot is None:
                        # Round 10: the re-read only supplies the
                        # identity the probe did not carry. When the
                        # probe already observed the child (same
                        # fingerprint - the early check above passed),
                        # the re-read can never overwrite it: a stale
                        # or lying re-read reporting the ORIGINAL
                        # fingerprint must not launder a replacement's
                        # slot observations past the comparison.
                        post_boot = re_boot2
            except Exception:  # noqa: BLE001 - keep whatever the probe saw
                pass
            if post_boot != boot:
                log.info(
                    "slotcache: child replaced during the bootstrap - "
                    "dropping the bootstrap observations (#1148)"
                )
                _own_gate()
                return
            # Issue #1304 review (major, "two missing fingerprints"): a
            # status-less router carries NO child identity, and two
            # missing fingerprints are not same-child evidence - None
            # equals None. The memory and ledger checks below compare
            # records banked under the CURRENT (None) boot, and a
            # REPLACEMENT child reuses the router's numeric slot ids
            # and task ids: with a recycled identity the "sole size
            # change on the tracked desk" could be the replacement's
            # own load, banked as the persona's BASE - a wrong BASE is
            # published to every later conversation. The identity
            # re-reads above cannot see a status-less swap either (the
            # replacement's entry is status-less too, so its fingerprint
            # is None as well). Require POSITIVE child continuity for
            # the attribution: without a fingerprint, skip the BASE save
            # while preserving gate ownership (the bootstrap ran; the
            # turn-end flush still checkpoints the conversation, and a
            # later turn's gate re-bootstraps under whatever child is
            # alive then). Simply rejecting every status-less save would
            # defeat #1304 - the gate and the flush keep working, only
            # the identity-blind BASE save is skipped.
            pin_attributed = False
            if boot is None:
                # #1304 review's identity guard: two missing
                # fingerprints are not same-child evidence. But the pin
                # (#1305) is an IDENTITY-FREE attribution: the pin names
                # the desk this conversation's own actions targeted, and
                # the aux prefill below ran under the slot lock - so
                # when the pin's desk is OBSERVED in the post-probe
                # snapshot AND idle, the conversation's desk IS
                # established, child identity notwithstanding. The idle
                # check mirrors the flush's busy-sibling retain (Round
                # 12): a desk that turned busy mid-window is a stranger
                # in flight, and photographing it as BASE is the wrong-
                # BASE harm this guard exists to prevent. Review round 2
                # (CodeRabbit #1447) added the landing-evidence half:
                # the pinned desk must show the bootstrap's SOLE size
                # footprint AND an undisturbed task id across the window
                # (below) - a sibling's mid-window activity on the pinned
                # desk is not the prefill's landing.
                # Without this shape the live status-less router never
                # banks a pin (every save action banks one), the pin tier
                # of _select_slot stays empty forever, and the biggest-
                # desk fallback parks every turn on one desk - which pays
                # full prefill on every massive conversation. The pin
                # names a DESK, never a bin: a replacement child's bin
                # directory is per-boot, so a recycled pin can at worst
                # misdirect a restore onto a desk holding a sibling's
                # leftovers, and the erase-then-restore bounds that damage
                # to one cold prefill - the exact bound _bank_pin's
                # docstring already accepted for stale pins.
                pin = (
                    _read_pin(api_base, preset, conversation_id)
                    if conversation_id is not None else None
                )
                # Round 5: the busy flag is NOT filtered here - a busy
                # pinned desk is caught below by _pin_still_busy, which
                # logs it as its own unattributable evidence (the
                # generic "no observed idle desk" line loses it).
                pin_desk = (
                    next(
                        (
                            s
                            for s in (post_slots or [])
                            if s.get("id") == pin
                        ),
                        None,
                    )
                    if pin is not None else None
                )
                if pin_desk is None:
                    log.info(
                        "slotcache: status-less router (no child identity) "
                        "and no observed IDLE pinned desk (pin %s) - the "
                        "bootstrap landing is not attributable; skipping "
                        "the BASE save (#1304 review)",
                        pin,
                    )
                    _own_gate()
                    return
                # Review hardening (CodeRabbit #1447): the pin names
                # WHERE the conversation's desk is; it does not prove
                # the bootstrap prefill LANDED there. The aux call
                # carries no slot target (the OpenAI-style API has
                # none - the router places it), and a stale pin can
                # name a desk a sibling re-served: the post-probe's
                # idle-pin observation would then photograph the
                # sibling's content as the persona's BASE. The one
                # landing fact the observations can add: the pinned
                # desk's observed size CHANGED across the bootstrap
                # window, and it is the ONLY desk that changed - a
                # second mover is indistinguishable from sibling
                # activity, and no change means the prefill left no
                # footprint where it ran. Require both before saving.
                # (Computed locally: the shared pre/post maps are built
                # further down for the identity-bearing paths, which do
                # not run on the pin path.)
                _pre_sizes = {s.get("id"): _n_obs(s) for s in _slots_snapshot}
                _post_sizes = {s.get("id"): _n_obs(s) for s in (post_slots or [])}
                changed_ids = [
                    sid
                    for sid in _post_sizes
                    if sid in _pre_sizes and _post_sizes[sid] != _pre_sizes[sid]
                ]
                pin_footprint = (
                    _n_obs(pin_desk) != _pre_sizes.get(pin_desk.get("id"))
                    and len(changed_ids) == 1
                    and changed_ids[0] == pin_desk.get("id")
                )
                # Review round 2 (CodeRabbit #1447): a sole size change
                # on the pinned desk is not landing evidence BY ITSELF.
                # A sibling completion can change the pinned desk's size
                # mid-window while THIS bootstrap runs elsewhere with no
                # size change (an equal-size landing leaves no footprint
                # of its own) - the sole-change check would then accept
                # the sibling's footprint as the prefill's landing.
                # Review round 3 (CodeRabbit #1447): the round-2
                # undisturbed-task-id check (id_task must HOLD) proved
                # too weak in both directions:
                # - two missing ids compare equal, so a sibling that
                #   moves the pinned desk at an equal size slips past
                #   the hold check while the bootstrap lands elsewhere;
                # - a real bootstrap completion ADVANCES the landing
                #   desk's id_task, so the hold check would skip the
                #   save the attribution is meant to make.
                # The correct evidence is POSITIVE and on BOTH sides:
                # the router mints a fresh task id per completion (the
                # round-14 shape the identity-bearing paths rely on),
                # so the pinned desk's id_task must ADVANCE across the
                # window, and NO other desk's id_task may move (a
                # sibling request ticks the id of the desk it touches -
                # a second mover is indistinguishable from sibling
                # activity on the pinned desk). Both facts together
                # show the pinned desk served exactly one request - the
                # bootstrap - and nothing else touched any desk.
                # Review round 4 (CodeRabbit #1447): the window's
                # opening observation is read right BEFORE the aux
                # prefill runs (the only model call this window's
                # process issues under the slot lock), so a sibling
                # tick that landed before the window opened is baked
                # into it and cannot masquerade as the prefill's
                # landing. The pre-probe map below is the SAME
                # snapshot (nothing touched the desks between the
                # window opening and the probe), kept for the round-3
                # mover checks.
                _pre_task_ids = {
                    s.get("id"): s.get("id_task") for s in _slots_snapshot
                }
                _post_task_ids = {
                    s.get("id"): s.get("id_task") for s in (post_slots or [])
                }
                pin_task_advanced = (
                    _pre_task_ids.get(pin_desk.get("id")) is not None
                    and _post_task_ids.get(pin_desk.get("id")) is not None
                    and _post_task_ids.get(pin_desk.get("id"))
                    != _pre_task_ids.get(pin_desk.get("id"))
                )
                _other_task_movers = [
                    sid
                    for sid in set(_pre_task_ids) | set(_post_task_ids)
                    if sid != pin_desk.get("id")
                    and _pre_task_ids.get(sid) != _post_task_ids.get(sid)
                ]
                # Review round 4 (CodeRabbit #1447): the round-3
                # checks never say WHICH request last used the pinned
                # slot. A sibling can finish ON the pinned slot before
                # the post-probe: the router mints a fresh id_task per
                # completion, so the sibling's advance satisfies the
                # bare "task id advanced" check even though the
                # sibling, not the bootstrap, last touched the desk -
                # and the save would photograph the sibling's state as
                # the persona's BASE. The window's OPENING observation
                # (_pre_call_tasks, read right BEFORE the aux prefill
                # ran - the only model call this window's process
                # issues under the slot lock) supplies the missing
                # fact: the pinned desk's task id must sit ABOVE the
                # opening value at the post-probe. A sibling tick that
                # landed before the window opened is baked into the
                # opening value and cannot masquerade as the prefill's
                # landing evidence; the positive advance past the
                # opening is the prefill's own completion. The
                # sole-size-footprint and no-other-mover checks (round
                # 3, kept) bound the window to one request on the
                # pinned desk.
                #
                # Review round 5 (CodeRabbit #1447): the during-window
                # sibling shape (a sibling finishing on the pinned desk
                # AFTER the prefill) is no longer a bounded limit - the
                # landing probe below separates it. The pre-window tick
                # shape stays rejected (the tick is baked into the
                # opening and the post-probe advance cannot be told
                # from the prefill's own).
                _pin_open_t = _pre_call_tasks.get(pin_desk.get("id"))
                _pin_post_t = _post_task_ids.get(pin_desk.get("id"))
                _pin_positively_advanced = (
                    _pin_open_t is not None
                    and _pin_post_t is not None
                    and _pin_post_t > _pin_open_t
                )
                # Review round 5 (CodeRabbit #1447): the checks above
                # are task-id and size evidence only - the cumulative
                # post-probe snapshot carries BOTH completions when a
                # sibling finishes on the pinned desk DURING the window,
                # after the prefill, and no fact in it separates the
                # sibling's tick from the prefill's own. The LANDING
                # PROBE (_landing_slots, read right after the aux
                # prefill - the only model call this window's process
                # issues under the slot lock) is the separating
                # observation: it shows the window's own landing BEFORE
                # any sibling's post-prefill completion can land. The
                # pinned desk must hold THIS snapshot's task id AND size
                # at the post-probe: a sibling completion after the
                # landing probe ticks the desk's id_task past the probe's
                # observation, and the cumulative post-probe snapshot no
                # longer matches the landing probe - the save is skipped
                # instead of photographing the sibling's state as BASE.
                # A failed landing read (_landing_slots None) carries no
                # evidence: skip (a missing BASE costs one prefill, a
                # wrong BASE costs every later conversation). The busy
                # flag is checked too: a desk mid-task at the post-probe
                # has a request in flight on it - unattributable.
                _landing_pin = next(
                    (
                        s
                        for s in (_landing_slots or [])
                        if s.get("id") == pin_desk.get("id")
                    ),
                    None,
                )
                _pin_landing_holds = (
                    _landing_pin is not None
                    and _n_obs(_landing_pin) == _n_obs(pin_desk)
                    and _landing_pin.get("id_task") == _post_task_ids.get(
                        pin_desk.get("id")
                    )
                )
                _pin_still_busy = bool(pin_desk.get("is_processing"))
                # Review round 6 (CodeRabbit #1447): the landing probe
                # is a SEPARATE HTTP read taken after the aux prefill
                # returns, not an atomic observation of its completion.
                # A sibling can finish on the pinned desk in the gap -
                # before that read - and the probe then photographs the
                # CUMULATIVE state: the prefill's footprint plus the
                # sibling's tick, indistinguishable from a clean window
                # in every observation the guards above collect. The
                # prefill is the window's ONLY model call and the slot
                # lock keeps it from interleaving with itself, and the
                # router mints a fresh id_task per completion whose
                # value IS the desk's prior value + 1 - so a window
                # carrying N completions advances the desk's id_task
                # by exactly N, and an advance of EXACTLY 1 across the
                # whole window is the single-completion shape. Any
                # other count - a sibling's tick before the landing
                # probe folds into the first post-prefill observation
                # and can never be unwoven from the cumulative counts -
                # carries no attribution: skip. (The check is a COUNT,
                # not the value 1: the router's ids need not start near
                # zero - round 4's lesson, kept.) A missing router shape
                # (absent or non-numeric id_task on either side) also
                # carries no evidence: skip, same direction as a failed
                # landing read.
                _pin_open_t_raw = _pre_call_tasks.get(pin_desk.get("id"))
                _pin_post_t_raw = _post_task_ids.get(pin_desk.get("id"))

                def _pos_int(v):
                    return isinstance(v, int) and not isinstance(v, bool)

                _pin_single_advance = (
                    _pos_int(_pin_open_t_raw)
                    and _pos_int(_pin_post_t_raw)
                    and _pin_post_t_raw == _pin_open_t_raw + 1
                )
                # NAMED, BOUNDED LIMIT (kept, not closed): a sibling
                # that finished on the pinned desk BEFORE the window
                # opened is baked into the window opening value and
                # invisible to the advance count - the pre-call probe
                # snapshot IS the window's opening observation, and no
                # observation inside this window predates it. A
                # pre-window tick therefore looks identical to a clean
                # window in every count this guard collects. The bound
                # is the one _bank_pin's docstring already accepted for
                # stale pins: a misattributed desk's leftovers cost at
                # most one cold prefill, because the erase-then-restore
                # at restore time wipes whatever the desk holds before
                # the conversation's own content lands.
                if not (pin_footprint and pin_task_advanced
                        and not _other_task_movers
                        and _pin_positively_advanced
                        and _pin_landing_holds
                        and not _pin_still_busy
                        and _pin_single_advance):
                    log.info(
                        "slotcache: status-less router - the pinned desk "
                        "%s shows no attributable bootstrap footprint "
                        "(sole size change: %s, task id advanced across "
                        "the window: %s, other movers: %s, positively "
                        "advanced past the window's opening: %s, the "
                        "landing probe holds: %s, still busy at the "
                        "post-probe: %s, the window's task advance is "
                        "exactly the prefill's own single completion: %s; "
                        "changed desks: %s) - the prefill's landing is "
                        "not evidenced; skipping the BASE save "
                        "(#1447 review)",
                        pin_desk.get("id"), pin_footprint,
                        pin_task_advanced, _other_task_movers,
                        _pin_positively_advanced, _pin_landing_holds,
                        _pin_still_busy, _pin_single_advance, changed_ids,
                    )
                    _own_gate()
                    return
                log.info(
                    "slotcache: status-less router - the conversation's "
                    "pin names desk %s, observed in the post-probe "
                    "snapshot WITH the bootstrap's size footprint and a "
                    "fresh task id, and no other desk moved; attributing "
                    "the bootstrap landing to it (identity-free pin "
                    "attribution)",
                    pin_desk.get("id"),
                )
                boot_observed = pin_desk
                boot_slot = pin_desk.get("id")
                # The pin + the observed footprint + the undisturbed
                # task id ARE the attribution: skip the anchor machinery
                # below (it reads id_task continuity across the window,
                # which a recycled task id cannot corroborate on a
                # status-less router).
                pin_attributed = True
            remembered = (
                state.get("slot")
                if state.get("boot") == boot and state.get("slot") is not None
                else None
            )
            pre_sizes = {s.get("id"): _n_obs(s) for s in _slots_snapshot}
            post_sizes = {s.get("id"): _n_obs(s) for s in (post_slots or [])}
            pre_tasks = {s.get("id"): s.get("id_task") for s in _slots_snapshot}
            post_tasks = {
                s.get("id"): s.get("id_task") for s in (post_slots or [])
            }
            changed = [
                s
                for s in (post_slots or [])
                if s.get("id") in pre_sizes
                and post_sizes[s.get("id")] != pre_sizes[s.get("id")]
            ]
            if pin_attributed:
                pass  # the pin's observed desk IS the attribution above
            elif remembered is not None:
                desk = next(
                    (s for s in (post_slots or []) if s.get("id") == remembered),
                    None,
                )
                if desk is None:
                    # The tracked desk is not in the snapshot (child
                    # swap): no observation says where the prefill
                    # landed.
                    log.info(
                        "slotcache: tracked slot %s not observable after "
                        "the aux prefill - skipping the BASE save (#1148)",
                        remembered,
                    )
                    _own_gate()
                    return
                # Round 6 - the concurrent case. The observations must
                # PIN the bootstrap's landing, and a size change alone
                # never does: a sibling request can grow a desk during
                # the same interval (the cache lock does not hold
                # other chats' model calls), and a bootstrap that
                # landed at an equal size leaves NO size footprint
                # where it ran. Two facts are required before the
                # save, and they are independent:
                #
                # 1. FOOTPRINT: exactly one desk's size changed
                #    across the call, and it is the tracked desk.
                #    The memory anchors WHICH desk the conversation
                #    owns; the observation must anchor WHERE the
                #    prefill landed. When a second desk moved too, or
                #    the tracked desk did not change at all, the
                #    landing is indistinguishable from a sibling's.
                # 2. LEDGER ANCHOR: the #971 post-task record
                #    corroborates the tracked desk - its id_task did
                #    not move across the call AND no other desk's
                #    id_task moved either. Without that, the tracked
                #    desk's size change may BE the sibling's while
                #    the bootstrap landed at an equal size on another
                #    desk - the size change carries no landing
                #    evidence (rounds 5/6).
                #
                # When either fact is missing, skip the save (the next
                # gate bootstraps again; a wrong BASE is worse than a
                # missing one).
                changed_ids = [s.get("id") for s in changed]
                sole_footprint = (
                    len(changed) == 1
                    and changed[0].get("id") == remembered
                )
                anchor_task = (
                    state.get("id_task")
                    if state.get("conversation_id") == conversation_id
                    and state.get("id_task") is not None
                    else None
                )
                anchor_held = (
                    anchor_task is not None
                    and pre_tasks.get(remembered) == anchor_task
                    and post_tasks.get(remembered) == anchor_task
                )
                nothing_moved = not any(
                    pre_tasks.get(sid) != post_tasks.get(sid)
                    for sid in set(pre_tasks) | set(post_tasks)
                )
                if sole_footprint and anchor_held and nothing_moved:
                    # The tracked desk is the only desk whose size
                    # changed, and its ledger anchor is unchanged and
                    # undisturbed: the memory and the observation
                    # agree on the landing.
                    boot_observed = changed[0]
                    boot_slot = desk.get("id")
                elif (
                    not changed
                    and nothing_moved
                    and anchor_held
                ):
                    # No desk's size changed and no desk's id_task
                    # moved: the router's prefix-match shortcut (the
                    # prefill matched the content the desks already
                    # hold). An unchanged size proves nothing about
                    # where THIS prefill landed on its own (round 4:
                    # an equal-size bootstrap on an UNTRACKED desk
                    # looks identical), but the #971 anchor is
                    # unchanged and undisturbed across the whole
                    # interval - nothing moved anywhere - so the
                    # prefill ran where the memory says the
                    # conversation lives.
                    boot_observed = desk
                    boot_slot = desk.get("id")
                else:
                    log.info(
                        "slotcache: bootstrap prefill landing not "
                        "attributable (sole footprint on tracked: %s, "
                        "ledger anchor held: %s, nothing moved: %s, "
                        "changed desks: %s) - skipping the BASE save "
                        "(#1148)",
                        sole_footprint, anchor_held, nothing_moved,
                        changed_ids,
                    )
                    _own_gate()
                    return
            else:
                # Round 7 - the no-memory concurrent case. With no
                # remembered slot there is no in-process memory to
                # corroborate the landing (the ledger anchor path
                # needs one), so the SOLE evidence is the size
                # footprint - and a footprint is not an attribution:
                # a sibling request that grew a desk during the same
                # interval is indistinguishable from the bootstrap's
                # landing. Require the ledger anchor to corroborate
                # the replaced desk: the #971 post-task record for
                # this conversation must be on this boot and name the
                # same desk whose size changed to a new value. When
                # attribution is uncertain (no record, or the record
                # names another desk), skip the save - the next gate
                # bootstraps again; a wrong BASE is worse than a
                # missing one.
                # The corroboration is the #971 post-task record:
                # the most recent observation that named this
                # conversation's desk. None -> unattributable. The
                # ledger is RE-READ here: the branch-local `ledger`
                # predates the aux prefill and a concurrent sibling's
                # save may have landed a record since.
                anchor, anchor_task, anchor_prompt, _anchor_ts = (
                    _record_slot(
                        read_ledger(api_base, preset), conversation_id, boot
                    )
                )

                replaced = [
                    s
                    for s in (post_slots or [])
                    if s.get("id") in pre_sizes
                    and post_sizes[s.get("id")] != pre_sizes[s.get("id")]
                    and post_sizes[s.get("id")] not in set(pre_sizes.values())
                ]
                # Round 8: the corroboration is only sound when the
                # observations ALSO pin the bootstrap's landing - the
                # replaced desk must be the ONLY desk whose size moved
                # across the call (the sole footprint). A second desk's
                # movement is indistinguishable from the bootstrap's
                # activity: the pre-existing checkpoint names where a
                # PREVIOUS save targeted, never where THIS prefill
                # landed, and a sibling that moved another desk during
                # the interval makes the window unattributable.
                # Round 8 (finding 2): the corroboration must describe
                # THIS bootstrap and nothing else. The anchor names the
                # replaced desk, but a prior checkpoint only says where
                # a PREVIOUS save targeted - it corroborates the landing
                # ONLY while the anchor is tied to THIS prompt head and
                # observed on the desk it names (round 13, below).
                anchor_tied = anchor_prompt == base_name
                # Round 13 (finding 2, current-key variant): the
                # prompt-key tie alone is not landing evidence - a
                # prior record with the CURRENT prompt key names where
                # a PREVIOUS save targeted, and a sibling request can
                # wear the anchor's name. The separation is the record
                # OBSERVED DESK: the #971 record publishes the anchor
                # desk's id_task as observed AT THE SAVE, and the
                # bootstrap's pre-window is the same pre-call
                # observation - the anchor desk must sit at the banked
                # task id BEFORE the aux prefill runs. When it does,
                # the record describes the desk the conversation held
                # entering this window, and the sole replacement on
                # that desk is the bootstrap's footprint (the round-7
                # positive control: a real banked record's task id is
                # the anchored desk's observed id at save time, so
                # the control is preserved). When the anchor desk's
                # task id does NOT sit at the banked id - a sibling
                # moved it before the prefill - the record does not
                # describe the desk entering the window, the sole
                # footprint can BE the sibling's (an equal-size
                # bootstrap landing elsewhere leaves no size footprint
                # of its own), and the save is skipped (the bot's
                # current-key demand).
                anchor_observed = (
                    anchor_task is not None
                    and pre_tasks.get(anchor) == anchor_task
                )
                # Round 14 (concurrent DURING-window sibling): the pre-window
                # observation proves what the anchor desk held ENTERING the
                # window - it says nothing about the window itself. A sibling
                # can move the anchored desk's id_task while the aux prefill is
                # in flight, and an equal-size bootstrap landing on ANOTHER
                # desk leaves no size footprint of its own - the sole size
                # change in the window would then BE the sibling's, and the
                # save would bank the sibling's context as BASE. The anchored
                # desk must therefore be undisturbed across the WHOLE interval:
                # its task id must hold from the pre-window through the
                # post-probe. (The round-6 no-other-desk-moved rule is NOT
                # applied here: the router mints a fresh task id per
                # completion, so a sibling request ticks the task ids
                # of desks it touches - an id_task move on another desk
                # carries no landing evidence about THIS bootstrap; the
                # sole-footprint check plus the anchor hold carry it.)
                anchor_held_across = (
                    anchor is not None
                    and pre_tasks.get(anchor) == post_tasks.get(anchor)
                )
                if (
                    len(replaced) == 1
                    and replaced[0].get("id") == anchor
                    and anchor_tied
                    and anchor_observed
                    and anchor_held_across
                ):
                    # Attributable: the one desk whose context was
                    # REPLACED (its new size belongs to no other desk),
                    # corroborated by the record tied to THIS prompt
                    # head AND observed on that desk entering the
                    # window - the record describes the conversation's
                    # pre-window desk, so the sole footprint is the
                    # bootstrap's, not a sibling's.
                    boot_observed = replaced[0]
                    boot_slot = replaced[0].get("id")
                else:
                    log.info(
                        "slotcache: bootstrap slot not attributable after "
                        "the aux prefill (%d replacement(s) observed, "
                        "ledger anchor %s, anchor tied %s, anchor "
                        "observed %s, anchor held across %s) - skipping "
                        "the BASE save (#1148)",
                        len(replaced), anchor, anchor_tied,
                        anchor_observed, anchor_held_across,
                    )
                    _own_gate()
                    return


            # Review round 7 (CodeRabbit #1447), REDESIGNED round 8: the

            # attribution evidence above was collected against the

            # post-probe snapshot, but the save POST happens AFTER it -

            # the gate awaits model identity reads in between, and the

            # slot lock does not serialize SIBLING model calls. A

            # sibling can complete on the attributed desk inside that

            # gap, and the save would photograph the sibling's state as

            # BASE from evidence that was true when taken. The save

            # therefore carries its OWN evidence, on BOTH sides of the

            # POST:

            #

            # BEFORE: one revalidation /slots read. The attributed desk

            # must still hold the attributed state - the same task id

            # AND the same token size, idle - or the save skips. This

            # narrows the gap; it cannot close it (no router primitive

            # saves conditionally).

            #

            # AFTER (the half that binds, round 8): a verification

            # /slots read right after the POST. The save bumps the

            # desk's id_task itself (every slot action does), so the

            # VERIFIED desk must show id_task ABOVE the revalidation

            # value and the SAME size: the save ran on a desk that held

            # the attributed content and was not retasked in between.

            # A sibling that lands between the revalidation read and

            # the save POST breaks one of the two facts - the desk's

            # size no longer matches the attribution, or an extra task

            # bump shows the desk was retasked inside the gap - and the

            # ledger write below is SKIPPED (the pre-save receipt does

            # not establish what the save wrote; the post-save read

            # does). The only shape this cannot see is a sibling

            # landing between the verification read and the router's

            # own write, which leaves the DESK wrong but the BIN right

            # (the save completed before the sibling touched it): the

            # bin holds the persona's prefix, and the next turn's

            # attribution treats the dirtied desk as unattributed for

            # its own saves.

            _reval_slots = None
            try:
                _reval = await _get_json(
                    _router_base(api_base), f"/slots?model={preset}",
                    3.0, api_key=api_key,
                )
                if isinstance(_reval, list):
                    _reval_slots = [
                        s for s in _reval if isinstance(s, dict)
                    ] or None
            except Exception:  # noqa: BLE001 - no revalidation evidence
                _reval_slots = None
            _reval_desk = next(
                (
                    s
                    for s in (_reval_slots or [])
                    if s.get("id") == boot_slot
                ),
                None,
            )
            _reval_ok = (
                _reval_desk is not None
                and _reval_desk.get("id_task")
                == boot_observed.get("id_task")
                and _n_obs(_reval_desk) == _n_obs(boot_observed)
                and not _reval_desk.get("is_processing")
            )
            if not _reval_ok:
                log.info(
                    "slotcache: the attributed desk %s no longer holds "
                    "the attributed state at the save (revalidation "
                    "read: %s) - a sibling's completion may have landed "
                    "between the post-probe and the save; skipping the "
                    "BASE save (#1447 review round 7)",
                    boot_slot,
                    "no snapshot" if _reval_desk is None else {
                        "id_task": _reval_desk.get("id_task"),
                        "n_prompt_tokens": _reval_desk.get(
                            "n_prompt_tokens"
                        ),
                        "is_processing": _reval_desk.get("is_processing"),
                    },
                )
                _own_gate()
                return
            try:
                # #1148: the aux prefill above ran under the router's
                # placement; the BASE is saved from the OBSERVED slot,
                # not hardcoded 0 and not the pre-call guess.
                # #1305: the observed landing becomes the pin - the
                # attribution machinery below established WHERE this
                # conversation's prefill actually is.
                save_resp = await _slot_action(
                    api_base, preset, boot_slot, "save", filename=base_name,
                    api_key=api_key, conversation_id=conversation_id,
                )
            except (_Degraded, httpx.HTTPError) as e:
                log.warning("slotcache: base save %s failed: %s", base_name, e)
                return
            # Review round 8 (CodeRabbit #1447): VERIFY what the save
            # wrote - one /slots read right after the POST. The save
            # bumps the desk's id_task itself, so the desk must show a
            # task id ABOVE the revalidation value AND the attributed
            # size: the save ran on the attributed content and was not
            # retasked in between. Any other shape - a size that no
            # longer matches, a desk gone busy, a read failure - means
            # the window's evidence no longer describes what landed in
            # the bin: the save stays on the router's disk (no delete
            # API, #557) but the LEDGER never records it, so it is
            # never a restore candidate (the ledger is the candidacy
            # list, the same quarantine direction as the #1179 chain
            # check). Gate ownership is published so the turn's flush
            # still checkpoints the conversation.
            _verif_slots = None
            try:
                _verif = await _get_json(
                    _router_base(api_base), f"/slots?model={preset}",
                    3.0, api_key=api_key,
                )
                if isinstance(_verif, list):
                    _verif_slots = [
                        s for s in _verif if isinstance(s, dict)
                    ] or None
            except Exception:  # noqa: BLE001 - no verification evidence
                _verif_slots = None
            _verif_desk = next(
                (
                    s
                    for s in (_verif_slots or [])
                    if s.get("id") == boot_slot
                ),
                None,
            )
            _reval_task = (
                _reval_desk.get("id_task") if _reval_desk else None
            )
            _verif_task = (
                _verif_desk.get("id_task") if _verif_desk else None
            )

            def _pos_int(v):
                return isinstance(v, int) and not isinstance(v, bool)

            _verif_ok = (
                _verif_desk is not None
                and _pos_int(_reval_task)
                and _pos_int(_verif_task)
                # Round 9 (CodeRabbit #1447): EXACTLY +1, not "any
                # increase". The save's own retask is one completion -
                # the same count discipline the round-6 window guard
                # uses. A sibling completing in the revalidation→save
                # gap adds its OWN bump, so the gap shows two: _verif_ok
                # fails and the bin is not ledgered. (The +1 count does
                # not save the same-size-replacement shape by itself -
                # the SIZE check below is what rejects it: a same-size
                # sibling replacement swaps content the attribution
                # never photographed, and the post-save size no longer
                # matches boot_observed.)
                and _verif_task == _reval_task + 1
                and _n_obs(_verif_desk) == _n_obs(boot_observed)
                and not _verif_desk.get("is_processing")
            )
            if not _verif_ok:
                log.info(
                    "slotcache: the save's verification read does not "
                    "confirm the attributed desk %s (revalidation task %s, "
                    "post-save task %s, size %s vs the attributed %s, "
                    "busy: %s) - a sibling may have landed between the "
                    "revalidation read and the save POST; NOT ledgering "
                    "the bin (#1447 review round 8)",
                    boot_slot, _reval_task, _verif_task,
                    _n_obs(_verif_desk) if _verif_desk else None,
                    _n_obs(boot_observed),
                    _verif_desk.get("is_processing")
                    if _verif_desk else None,
                )
                _SLOT_STATE[key] = {
                    "boot": boot,
                    "conversation_id": conversation_id,
                    "id_task": _verif_task
                    if _pos_int(_verif_task)
                    else boot_observed.get("id_task"),
                    "prompt_key": None,
                    "slot": boot_slot,
                }
                return
            if int(save_resp.get("n_saved") or 0) <= 0:
                log.info("slotcache: base save %s reported 0 tokens", base_name)
                return
            n_saved_base = int(save_resp.get("n_saved") or 0)
            # Issue #1349 review: the STRICT read - a failed read (None)
            # is the same unsafe case as an empty reread: persisting
            # from it would REPLACE the on-disk ledger. The pin bank
            # inside _slot_action already uses the strict read, so a
            # failed read never reaches here as a silent {}.
            ledger = _read_ledger_strict(api_base, preset)
            if ledger is None or not ledger:
                # #1349: the #1305 flush-path contract, applied here.
                # The save above BANKED the conversation's pin, and a
                # failed reread returns {} (read_ledger swallows every
                # read failure - it never raises OSError). Writing the
                # BASE bin into {} would REPLACE the file with the
                # single-entry snapshot and destroy the freshly banked
                # pin, every sibling entry, and the BASE entry itself
                # (the file on disk may still hold them) - so an empty
                # reread skips the ledger write outright. The save and
                # its pin bank already landed on the router; the next
                # gate re-bootstraps if needed.
                log.warning(
                    "slotcache: ledger reread for conv %s came back "
                    "empty after the base save - skipping the ledger "
                    "write so the on-disk ledger (pin included) is not "
                    "replaced",
                    conversation_id,
                )
                # #1354: a post-write verification read that came back
                # empty is the verify-mismatch incident class (#1349).
                # Metadata only; the workspace resolves best-effort from
                # the pinned conversation.
                try:
                    from backend.agent import incidents as _inc
                    _ws = ""
                    _ws_known = False
                    try:
                        from backend.db.database import (
                            get_conversation_meta as _meta,
                        )

                        _conv = await _meta(conversation_id)
                        if _conv is not None:
                            # #1444 review: a FAILED lookup must not fall
                            # back to the home workspace - the incident
                            # would land in the wrong log. Only a
                            # successful row (even with an empty/default
                            # workspace) establishes the destination.
                            _ws_known = True
                            _ws = (_conv or {}).get("workspace") or ""
                    except Exception:  # noqa: BLE001
                        pass
                    if _ws_known:
                        # #1445: async twin - bounded background writer.
                        await _inc.log_incident_async(
                            _ws, f"conv-{conversation_id}",
                            _inc.EVENT_VERIFY_MISMATCH,
                            "slotcache ledger reread came back empty after "
                            "the base save - ledger write skipped",
                        )
                except Exception:  # noqa: BLE001
                    pass
                # Issue #1349 review (finding 2): record the CONFIRMED
                # save desk, not the pre-call probe's desk. _own_gate()
                # publishes slot.get("id") - the probe's selection - but
                # the save above BANKED the pin for boot_slot, so memory
                # and pin would disagree; the next gate's probe prefers
                # memory over the pin (boot + conversation match), and a
                # restore onto the probe's desk would erase a sibling's
                # cache and re-bank the wrong pin. The pre-#1349 code
                # reached _record_post_task(slot_target=boot_slot), which
                # stored the observed desk - this restores that shape.
                # prompt_key stays None: no hot decision follows from an
                # empty reread. _own_gate() itself is NOT changed - its
                # other callers run before attribution, when boot_slot
                # is still None.
                _SLOT_STATE[key] = {
                    "boot": boot,
                    "conversation_id": conversation_id,
                    "id_task": boot_observed.get("id_task"),
                    "prompt_key": None,
                    "slot": boot_slot,
                }
                return
            ledger = _upsert_bin(
                ledger,
                {
                    "file": base_name,
                    "kind": "base",
                    "n_tokens": n_saved_base,
                    "n_written": _validated_n_written(save_resp, n_saved_base),
                    "boot": boot,
                    "id_task_at_save": boot_observed.get("id_task"),
                    "prompt_key": base_name,
                    # #1148 round 7: the desk this save landed on, so
                    # the NEXT gate (even with dead memory) has ledger
                    # corroboration for the conversation's desk.
                    "slot_target": boot_slot,
                    # Review round 8 (CodeRabbit #1447): the VERIFIED
                    # save - this entry only exists because the
                    # post-save read confirmed the desk above. The
                    # attrib block records what the verification read
                    # saw (the save's own bump included), for
                    # diagnostics and for any future consumer that
                    # needs the save-time desk state.
                    "attrib": {
                        "id_task": _verif_task,
                        "n_tokens": _n_obs(_verif_desk),
                        "verified": True,
                        "ts": time.time(),
                    },
                    "ts": time.time(),
                },
            )
            _write_ledger(api_base, preset, ledger)
            recorded = await _record_post_task(
                api_base, preset, conversation_id, base_name,
                slot_target=boot_slot, api_key=api_key,
            )
            log.info(
                "slotcache: base %s bootstrapped (%d tokens) for conv %s%s",
                base_name,
                int(save_resp.get("n_saved") or 0),
                conversation_id,
                f" id_task={recorded['id_task']}" if recorded else "",
            )
            return
        # Plain skip. The probe succeeded: record the observation even on
        # skip, so (a) the turn-end flush knows this conversation went
        # through the gate (its precondition), and (b) the fingerprint is
        # fresh for the next turn's hot-check. Only a hot decision extends
        # hotness under this prompt head; any other skip must not.
        _SLOT_STATE[key] = {
            "boot": boot,
            "conversation_id": conversation_id,
            "id_task": slot.get("id_task"),
            "prompt_key": base_name if decision["reason"] == "hot" else None,
            # #1148: the probe selected this desk; keep it.
            "slot": slot.get("id"),
        }
        log.info(
            "slotcache: conv %s gate=%s (%s)",
            conversation_id, decision["action"], decision["reason"],
        )


def _warm_candidate(
    ledger: dict,
    conversation_id: int,
    is_new_conversation: bool,
    base_name: str,
    history: list | None = None,
) -> str | None:
    """The bin this turn would restore if the child were loaded - the
    restore branches of decide() minus the hot path (an unloaded child is
    never hot). None = nothing worth a load cycle. Issue #1179: the same
    chain check as decide() - an unverifiable or mismatched conv bin is
    a cache miss here too."""
    base_entry = _bin_entry(ledger, base_name)
    if is_new_conversation:
        return base_name if base_entry else None
    conv_entry = _bin_entry(ledger, conv_bin_name(conversation_id))
    if conv_entry and conv_entry.get("prompt_key") == base_name:
        if chain_matches(conv_entry, history) is True:
            return conv_entry.get("file")
    return base_name if base_entry else None


async def refresh_post_task(
    model: str = "",
    effort: str | None = "",
    conversation_id: int = 0,
) -> None:
    """Re-record the slot's post-task id_task AFTER the turn's auxiliary
    model calls (completion verifier + title) have run (issue #971).

    flush() records id_task inline BEFORE the verifier and title run -
    those completions advance the slot's id_task (llama.cpp server-queue
    mints a fresh task id per completion), so the record goes stale by
    the time the next turn's gate reads it: the hot-check fails, the
    gate erases + restores the conv bin, and every steady-state turn
    pays the erase+restore cycle the hot path exists to avoid. This is
    the pre-#955 tail refresh (#955 comment: "the last call + the
    verifier + the title all advanced it"), restored as a separate step.

    Best-effort by contract: never raises, degrades silently. No slot
    POST happens here - only a read-back probe, so a dead child leaves
    the prior record (the hot-check cannot match a dead child anyway).
    """
    try:
        await _refresh_post_task_inner(model, effort, conversation_id)
    except Exception as e:  # noqa: BLE001 - degrade silently, always
        log.warning("slotcache: post-task refresh degraded: %s", e)


async def _refresh_post_task_inner(
    model: str,
    effort: str | None,
    conversation_id: int,
) -> None:
    from backend.agent import model_client
    from backend.agent.config import load_config

    cfg = model_client._resolve_call_cfg(dict(load_config()), model, effort)
    preset = resolve_preset(cfg)
    if not preset:
        return
    api_base = cfg["api_base"].rstrip("/")
    api_key = cfg.get("api_key") or ""
    key = _state_key(api_base, preset)
    if (_SLOT_STATE.get(key) or {}).get("conversation_id") != conversation_id:
        # This conversation never gated on this slot (subagent turn, busy
        # skip, other conversation owns the fingerprint) - nothing to
        # refresh; the next gate will re-establish the record.
        return
    lock = slot_lock(api_base, preset)
    async with lock:
        # Re-check ownership INSIDE the lock (same rule as flush): a
        # sibling gate can claim the slot while this waits for the lock.
        if (_SLOT_STATE.get(key) or {}).get("conversation_id") != conversation_id:
            return
        prompt_key = (_SLOT_STATE.get(key) or {}).get("prompt_key")
        await _record_post_task(
            api_base, preset, conversation_id, prompt_key, api_key=api_key
        )


async def flush(
    model: str = "",
    effort: str | None = "",
    conversation_id: int = 0,
    system_prompt: str = "",
    usage: dict | None = None,
    tools: list | None = None,
    history: list | None = None,
) -> None:
    """Turn-end checkpoint: save the slot (holding the just-finished turn's
    prefix) as this conversation's ONE bin, overwriting the previous one,
    and refresh the slot's recorded id_task. Best-effort, never raises.
    Call ONLY after the turn's model activity is done (same rule as gate:
    never while a completion is in flight).

    The post-task record is the coupled half of this call (issue #953
    incident): the completions of the turn advance the slot's id_task, so
    without recording it the NEXT gate's hot-check (boot + id_task +
    conversation + prompt_key) fails and the conversation goes cold
    (BASE fallback + full re-prefill). The conv-bin save (issue #963
    revert) is bounded by _prune_conv_bins - a LEDGER-ONLY bound: pruned
    bins stay on the router's disk (no delete API, #557), so the #953
    disk ACCUMULATION can still return; the cap bounds what is ever
    restored, not disk usage.

    tools: the same list gate() got - it keys the prompt head (base_name).
    None skips the save: a flush-recorded prompt_key computed without the
    tools fingerprint would not match the next gate's, silently demoting
    every later turn to base-fallback.

    Issue #1123 (ADR-0034): usage carries the turn's last model call's
    usage blob. When its prompt_tokens grew by less than
    CONV_SAVE_MIN_TOKEN_GROWTH since the ledger's recorded entry for this
    conversation, the full-state save is SKIPPED (the bookkeeping half
    still runs). None / no prompt_tokens: always save.

    Issue #1179: history is the REPLAYED conversation the turn ran with
    (loop's load_history() output at turn start). The conv entry records
    its chain hash (chain_key + chain_len) so the next gate can prove the
    bin still matches the replay before restoring it. An empty or absent
    history records NO chain - the entry stays unverifiable and the next
    gate falls back to the BASE for one turn (the conservative
    direction)."""
    if tools is None:
        log.warning(
            "slotcache: flush without tools - skipping (prompt-key "
            "integrity, round-6)",
        )
        return
    try:
        await _flush_inner(model, effort, conversation_id, system_prompt, usage,
                           tools, history)
    except Exception as e:  # noqa: BLE001 - degrade silently, always
        log.warning("slotcache: flush degraded: %s", e)


async def _flush_inner(
    model: str,
    effort: str | None,
    conversation_id: int,
    system_prompt: str,
    usage: dict | None,
    tools: list | None = None,
    history: list | None = None,
) -> None:
    from backend.agent import model_client
    from backend.agent.config import load_config

    cfg = model_client._resolve_call_cfg(dict(load_config()), model, effort)
    preset = resolve_preset(cfg)
    if not preset:
        return
    api_base = cfg["api_base"].rstrip("/")
    api_key = cfg.get("api_key") or ""
    key = _state_key(api_base, preset)
    if (_SLOT_STATE.get(key) or {}).get("conversation_id") != conversation_id:
        # This conversation never gated on this slot (subagent turn, busy
        # skip, other conversation owns the fingerprint) - nothing to save.
        return
    cached = cached_tokens(usage)
    if cached is not None:
        log.info(
            "slotcache: conv %s last call cached_tokens=%s",
            conversation_id, cached,
        )
    lock = slot_lock(api_base, preset)
    async with lock:
        # Re-check ownership INSIDE the lock (issue #557 review): a sibling
        # gate can claim the slot while this flush waits for the lock; the
        # pre-lock check above is then stale. Re-read fresh.
        if (_SLOT_STATE.get(key) or {}).get("conversation_id") != conversation_id:
            return
        probed = await _probe(
            api_base, preset, api_key=api_key,
            conversation_id=conversation_id,
        )
        if probed is None:
            # ROUND5: one bounded retry - a transient probe blip must not
            # erase a save this turn earned (live: conv-1047's 08:13:35
            # save only survived because its gate record did).
            await asyncio.sleep(0.5)
            probed = await _probe(
                api_base, preset, api_key=api_key,
                conversation_id=conversation_id,
            )
            if probed is None:
                return
        models_entry, slot, _slots_snapshot = probed
        boot = boot_fingerprint(models_entry)
        ledger = read_ledger(api_base, preset)
        bin_name = conv_bin_name(conversation_id)
        base_name = base_bin_name(api_base, preset, system_prompt, tools)
        router_base = _router_base(api_base)
        # Issue #1123 (ADR-0034): growth-gated save. The flush rewrites
        # the FULL KV state (~3 GB/bin for a 35B-class model, "wb"-
        # truncate) on EVERY completed turn - inline in the turn's wall
        # clock - even when the conversation grew by a few hundred
        # tokens. The turn's last call measured the real context size
        # (usage.prompt_tokens, persisted by set_conversation_usage);
        # compare it against the token count the ledger's conv entry
        # last recorded for this conversation. When the growth is under
        # CONV_SAVE_MIN_TOKEN_GROWTH, SKIP the save: the bin is stale by
        # less than the threshold, the next turn's hot path proves the
        # slot still holds the prefix, and a cold restore re-prefills
        # only the delta. The bookkeeping half is NOT skipped - the
        # record below still refreshes the post-task fingerprint, so
        # the next gate's hot-check matches exactly as with a fresh
        # save. No measurement (usage None / no prompt_tokens) or no
        # prior entry: always save (the conservative direction).
        # The skip additionally requires:
        # - the ledger entry's prompt_key equals base_name: a changed
        #   identity (e.g. plan mode flips the tools list) must refresh
        #   the checkpoint, or the ledger would keep the old key and
        #   the bin would be rejected after sibling eviction/restart.
        # - nonnegative growth: compaction SHRINKS the context, so a
        #   negative delta under this guard would keep a pre-compaction
        #   bin in place for another CONV_SAVE_MIN_TOKEN_GROWTH tokens
        #   while the compacted prompt would barely match it.
        prev_entry = _bin_entry(ledger, bin_name)
        measured = None
        if isinstance(usage, dict):
            try:
                measured = int(usage.get("prompt_tokens"))
            except (TypeError, ValueError):
                measured = None
        # #1148: the growth baseline is the SAVED BIN's state. When the
        # slot's observation DISAGREES with the ledger's recorded size,
        # the delta measured against the record is meaningless - a bin at
        # 5000 tokens vs an observation of 6000 would report zero growth
        # and skip the save forever, and later turns repeat the trick
        # while the bin stays at 5000 (the observation keeps chasing the
        # record). An unreliable baseline FORCES the save: growth stays
        # None and the skip below cannot fire. The skip is preserved for
        # the honest case - a baseline that matches the observation with
        # genuine growth under the threshold (ADR-0034's bounded
        # staleness).
        # Round 8 (#1148 review): the completed turn's own measurement
        # IS an observation - on a llama.cpp build whose idle /slots
        # entry reports the last request's prompt size, the slot's
        # number right after the turn is the COMPLETED PROMPT's size,
        # and comparing it with the saved bin's recorded size makes
        # every growing turn "unreliable" and rewrites the full bin
        # inline forever. When the slot's observation matches the
        # measured prompt (the slot demonstrably holds what the turn
        # just ran), the ledger's recorded size is a valid baseline.
        # When it matches neither (the slot holds something else - a
        # sibling's leftovers, a stale record), the baseline stays
        # unreliable and the save is forced.
        baseline_tokens = int(prev_entry.get("n_tokens") or 0) if prev_entry else None
        # Round 15 (finding 4): the growth baseline is the COMPLETED
        # PROMPT's size, and the completed prompt's size is observed on
        # the desk the measurement NAMES - not on whichever desk the
        # flush's probe happened to select. The unique measurement match
        # is resolved BEFORE the baseline is computed: when the measured
        # prompt matches exactly one desk, that desk's observation is
        # the turn's real footprint; the probe's pick is used only when
        # no unique match exists. (Without this, a probe selecting a
        # different slot - a sibling's 9000-token desk while the
        # conversation completed 100 tokens on its own - marked the
        # baseline unreliable and forced a full bin rewrite for a
        # sub-threshold growth.) The prompt-key and nonnegative-growth
        # checks below are unchanged.
        if measured is not None and measured > 0:
            _match = [
                s for s in _slots_snapshot
                if isinstance(s, dict) and _n_obs(s) == measured
            ]
            baseline_slot = _match[0] if len(_match) == 1 else slot
        else:
            baseline_slot = slot
        try:
            observed_prompt = int(baseline_slot.get("n_prompt_tokens") or 0)
        except (TypeError, ValueError):
            observed_prompt = 0
        observation_agrees = bool(
            measured is not None and observed_prompt > 0 and measured == observed_prompt
        )
        baseline_unreliable = bool(
            baseline_tokens is not None
            and observed_prompt > 0
            and observed_prompt != baseline_tokens
            and not observation_agrees
        )
        if baseline_unreliable:
            log.info(
                "slotcache: conv %s ledger size %d vs slot-observed %d - "
                "the baseline is unreliable, forcing the save (#1148)",
                conversation_id, baseline_tokens, observed_prompt,
            )
        growth = None
        if (
            prev_entry is not None
            and measured is not None
            and baseline_tokens is not None
            and not baseline_unreliable
        ):
            growth = measured - baseline_tokens
        if (
            prev_entry is not None
            and prev_entry.get("prompt_key") == base_name
            and growth is not None
            and 0 <= growth < CONV_SAVE_MIN_TOKEN_GROWTH
            # Issue #1179 (CodeRabbit round 1, outside-diff finding):
            # the skip may only KEEP a checkpoint the next gate can
            # still use. A legacy entry (no chain) or one whose chain
            # no longer matches the replay is unusable for every cold
            # gate - keeping it would hold the conversation on the BASE
            # fallback (a full history re-prefill after a fold) for
            # turns on end, until growth happens to cross the
            # threshold. Nonnegative prompt-token growth is not proof
            # the replay was not rewritten (a fold can shrink or hold
            # the size). When the chain does not verify, the rewrite
            # happens now and mints a usable checkpoint.
            and chain_matches(prev_entry, history) is True
        ):
            log.info(
                "slotcache: conv %s grew %d tokens since last save "
                "(< %d) - skipping the rewrite",
                conversation_id,
                growth,
                CONV_SAVE_MIN_TOKEN_GROWTH,
            )
            await _record_post_task(
                api_base, preset, conversation_id, base_name, api_key=api_key
            )
            return
        # Round 8 (#1148 review): the save must photograph the desk
        # that served the COMPLETED main request, not whichever desk
        # the flush's own probe selects. The gate's restore/bootstrap
        # records the conversation's target in the LEDGER's #971 entry
        # (slot_target); when that desk disagrees with the probe's
        # selection (the gate restored BASE into a different desk, e.g.
        # the memory was dead and biggest-desk picked another), the
        # main completion ran on the record's desk while the probe
        # selects the biggest - saving the probe's pick overwrites
        # conv-<id>.bin with a stranger's state. When the completed
        # request's desk cannot be identified (no slot_target on this
        # child's record), retain the previous checkpoint instead of
        # overwriting it: a stale bin still prefix-matches; a wrong bin
        # is worse than none.
        # The observation tied to the COMPLETED main request: when the
        # turn's measurement (usage.prompt_tokens) matches EXACTLY ONE
        # desk's observed size, that desk demonstrably holds what the
        # turn just ran - the main completion's desk. The probe's own
        # selection (biggest-desk with dead memory) and the record's
        # desk are NOT evidence of where the completion ran.
        identified = None
        if measured is not None and measured > 0:
            matches = [
                s for s in _slots_snapshot
                if isinstance(s, dict) and _n_obs(s) == measured
            ]
            if len(matches) == 1:
                identified = matches[0]
        state_rec = _SLOT_STATE.get(key) or {}
        # Round 10: the in-process memory counts as evidence ONLY while
        # it is TRUSTED - it names this conversation's desk under this
        # child's boot. Otherwise the LEDGER record is the only desk
        # source, and a stale in-process record (another conversation,
        # another child) can no longer shadow it.
        record_slot = _record_slot(ledger, conversation_id, boot)[0]
        if (
            state_rec.get("conversation_id") == conversation_id
            and state_rec.get("boot") == boot
            and state_rec.get("slot") is not None
        ):
            # The in-process memory is the FRESHER observation (the
            # gate's own action record for this conversation, this
            # child): it outranks the LEDGER record, which may be an
            # older or sibling-banked desk.
            record_slot = state_rec.get("slot")
        # Round 9: the unique match is EVIDENCE about where the
        # completion ran, so it outranks the record's desk in EVERY
        # branch - the record only names where an earlier action
        # targeted, and a record that disagrees with the measurement
        # cannot override it. When no desk matches the measurement
        # (usage absent, or the desk moved on after the turn), the
        # record's desk is NOT evidence either: retain the previous
        # checkpoint instead of overwriting it with a stranger's state.
        # Round 10: the record's desk is save evidence ONLY when the
        # measurement did not pinpoint a desk AND the record AGREES
        # with the probe's selection (both sources name the same desk).
        # A record that DISAGREES with the probe's selection - with or
        # without a unique measurement match - is not evidence of where
        # the COMPLETED request ran: with a match, the match wins; with
        # no match, the checkpoint is retained instead of overwritten.
        # The old "save the record's desk against the probe's
        # selection" branch is retired: the disagreement says nothing
        # about the completion's desk, and photographing either guess
        # risks a stranger's state.
        if identified is not None:
            if identified.get("id") != slot.get("id"):
                log.info(
                    "slotcache: conv %s's completed request matches "
                    "slot %s (%d tokens) while the probe selects %s - "
                    "saving the completion's desk (#1148)",
                    conversation_id, identified.get("id"), measured,
                    slot.get("id"),
                )
                slot = identified
            # (the match IS the probe's selection: save it.)
        elif record_slot is None:
            log.info(
                "slotcache: conv %s has no slot record at flush - "
                "retaining the previous checkpoint (#1148)",
                conversation_id,
            )
            # Round 15 (finding 5): ownership stays separate from
            # hotness on an unattributed retain. This branch rejected
            # the probe's selection as unattributable - the
            # completion's desk is NOT established - so the record
            # publishes NO prompt head: prompt_key None. A record
            # carrying base_name would let the NEXT gate's hot-check
            # match on a desk this flush just rejected (the tail
            # refresh preserves the record), and the conversation
            # would skip restoring the bin it still needs.
            await _record_post_task(
                api_base, preset, conversation_id, None, api_key=api_key
            )
            return
        elif record_slot != slot.get("id"):
            # Round 10: no unique measurement match, and the record
            # DISAGREES with the probe's selection. The record only
            # names where an earlier action targeted - it cannot say
            # the completion ran there - so the checkpoint is retained
            # instead of overwritten with a stranger's state. (Round 9
            # saved the record's desk in this shape; that branch is
            # retired.)
            log.info(
                "slotcache: conv %s's record names %s while the probe "
                "selects %s and no desk matches the measurement - "
                "retaining the previous checkpoint (#1148)",
                conversation_id, record_slot, slot.get("id"),
            )
            # Round 15 (finding 5): no prompt head on the retain - the
            # conversation's slot is not established, so the record
            # must not mark any desk hot for this prompt head.
            await _record_post_task(
                api_base, preset, conversation_id, None, api_key=api_key
            )
            return
        elif (
            boot is None
            and identified is None
            # Review round 2 (CodeRabbit #1447): the pin-agreement
            # exemption that briefly lived here is RETIRED. On a
            # status-less router _select_slot already prefers the idle
            # pin, so pin agreement REPEATS the selection - it does not
            # establish where the completed request ran. With no unique
            # completion measurement the agreement is the only
            # attribution, and photographing the agreed desk can
            # overwrite the checkpoint with a sibling's state (the
            # completion may have run on another desk). The #1304
            # retain stands unconditionally: a unique measurement still
            # saves (identified), everything else retains.
        ):
            # Issue #1304 review (minor, turn-end flush): a
            # status-less router carries no child identity, and
            # two missing fingerprints are not same-child
            # evidence - None equals None in the memory and
            # ledger checks above. When the flush still owns this
            # conversation, no unique completion measurement
            # identifies its desk (no measurement at all - usage
            # absent, or a measurement that matches ZERO desks or
            # SEVERAL), and no in-process memory pins the desk to
            # a different slot than the probe's selection: with a
            # measurement present but unmatched, or none at all
            # while the earlier numeric slot agrees with the
            # probe's idle selection, the agreement proves
            # nothing about WHERE the completion ran, and the
            # recorded task id was never compared. Saving the
            # probe's pick could overwrite the conversation's
            # bin with another request's slot after a child
            # replacement. Retain the previous checkpoint instead
            # (a stale bin still prefix-matches; a wrong bin is
            # worse than none), with no prompt head published on
            # the retain - the same rule as the other
            # unattributable retains (round 15).
            log.info(
                "slotcache: conv %s on a status-less router with "
                "no desk matching the measurement - the "
                "completion's desk is not attributable; "
                "retaining the previous checkpoint (#1304 "
                "review)",
                conversation_id,
            )
            await _record_post_task(
                api_base, preset, conversation_id, None, api_key=api_key
            )
            return
        elif measured is None and any(
            s.get("is_processing") for s in _slots_snapshot
        ):
            # Round 12 (review round 11 re-flag): no measurement AND a
            # slot in the snapshot is BUSY. The probe's selected slot
            # is ALWAYS idle (_select_slot picks idle only), so the
            # busy check must inspect the FULL snapshot: a busy slot
            # means another request is mid-flight on some desk, and
            # with no measurement the completion's desk is not
            # attributable - the busy desk is where traffic plausibly
            # moved, and photographing the agreed idle desk would
            # overwrite the checkpoint with a stranger's state.
            # Retain. (Round 11 checked is_processing on the selected
            # slot, which can never be busy - dead code.)
            log.info(
                "slotcache: conv %s's agreed desk %s has a busy sibling "
                "and no desk matches the measurement (no usage) - the "
                "completion's desk is not attributable; retaining the "
                "previous checkpoint (#1148)",
                conversation_id, slot.get("id"),
            )
            # Round 15 (finding 5): no prompt head on the retain - the
            # busy sibling makes every desk in the snapshot a stranger's
            # possibility, so none may be marked hot for this head.
            await _record_post_task(
                api_base, preset, conversation_id, None, api_key=api_key
            )
            return
        # (Round 10, the bot's first shape: no unique match AND the
        # record AGREES with the probe's selection on an IDLE desk, with
        # NO busy sibling in the snapshot. The record names where the
        # gate's own action targeted this same desk, so the
        # pre-#1148 behavior stands - the flush photographs the
        # conversation's desk. The record's desk is save evidence ONLY
        # in this agreeing shape; a disagreeing record never saves,
        # and Round 12: an agreement while ANY sibling slot is busy is
        # not evidence either - the branch above retains.)
        # (the match IS the probe's selection, or the record agrees
        # with it - fall through and save `slot`.)
        try:
            # #1148: save the TARGETED slot (the conversation's), not
            # hardcoded slot 0 - the aux completions that ran before the
            # flush park their leftovers elsewhere.
            # #1305: the flush's save target becomes the pin too - the
            # desk the completed turn actually ran on.
            save_resp = await _slot_action(
                api_base, preset, slot.get("id"), "save", filename=bin_name,
                api_key=api_key, conversation_id=conversation_id,
            )
        except (_Degraded, httpx.HTTPError) as e:
            # #965 review: the SAVE is best-effort, the bookkeeping is
            # not - an early return here skipped _record_post_task and
            # left the pre-turn id_task on record, so the next gate's
            # hot-check failed and a successful turn still went cold
            # (BASE fallback + full re-prefill). A failed save bumps
            # nothing, so the record read back below is exactly the
            # post-completion id_task the next turn needs.
            log.warning("slotcache: save %s failed: %s", bin_name, e)
            save_resp = None
        if save_resp is not None and int(save_resp.get("n_saved") or 0) <= 0:
            # Same cold-next-turn symptom as a failed save: keep the
            # bookkeeping, just record nothing in the ledger.
            log.info(
                "slotcache: save %s reported 0 tokens, not recorded",
                bin_name,
            )
            save_resp = None
        if save_resp is None:
            await _record_post_task(
                api_base, preset, conversation_id, base_name, api_key=api_key
            )
            log.info(
                "slotcache: conv %s flushed bookkeeping without a checkpoint",
                conversation_id,
            )
            return
        n_saved = int(save_resp.get("n_saved") or 0)
        entry = {
            "file": bin_name,
            "kind": "turn",
            "conversation_id": conversation_id,
            "n_tokens": n_saved,
            # Issue #1122: never record a zero-byte entry from a save
            # that reports tokens but no byte count.
            "n_written": _validated_n_written(save_resp, n_saved),
            "boot": boot,
            "id_task_at_save": slot.get("id_task"),
            "prompt_key": base_name,
            # #1148 round 7: the desk this checkpoint landed on - the
            # ledger corroboration the no-memory bootstrap path needs.
            "slot_target": slot.get("id"),
            "ts": time.time(),
        }
        # Issue #1179: fingerprint the conversation the bin covers - hash
        # on save so the next gate can verify on load. The turn-start
        # replay is the observation; its non-exempt prefix is what the
        # recorded chain pins (the exempt tail is the save-side policy
        # for how much live tail the bin is not accountable for - the
        # load side verifies exactly the recorded prefix, however far
        # the replay has grown since). No keyable history -> no chain
        # fields: the entry stays unverifiable and the next gate falls
        # back to the BASE for one turn.
        chain = chain_key_of(history)
        if chain is not None:
            entry["chain_key"], entry["chain_len"] = chain
        # #1305 review: the save above BANKED the target pin through
        # _slot_action's ledger write. `ledger` was read BEFORE the
        # save, so upserting into it and writing would REPLACE the
        # file with a snapshot missing the fresh pin (removing a first
        # pin or restoring the previous slot). Reread after the action
        # succeeded, exactly like the BASE-save path does. A failed
        # read returns {} and never raises OSError, so the except
        # branch is only a defensive floor: the REAL guard is the
        # empty-reread check below. Writing a checkpoint from a failed
        # reread would REPLACE the file with the upserted single-entry
        # snapshot and erase the freshly banked pin plus every other
        # ledger entry (the file still holds them) - so an empty
        # reread skips the write outright. The pin survives in the
        # file and the next flush rereads it.
        try:
            # Issue #1349 review: the STRICT read - a failed read (None)
            # and an empty reread are the same unsafe case: persisting
            # from either would REPLACE the on-disk ledger.
            ledger = _read_ledger_strict(api_base, preset)
        except OSError as e:  # noqa: BLE001 - defensive; strict read swallows
            log.warning("slotcache: ledger reread failed: %s", e)
            return
        if ledger is None or not ledger:
            # Empty or failed reread: the file on disk may still hold
            # the banked pin and older entries; do not overwrite it with
            # the single-entry snapshot.
            log.warning(
                "slotcache: ledger reread for conv %s came back empty - "
                "skipping the checkpoint write so the on-disk ledger "
                "(pin included) is not replaced",
                conversation_id,
            )
            return
        ledger = _upsert_bin(ledger, entry)
        # Issue #963: keep the conv-bin set bounded (issue #953's disk
        # motivation). Prune BEFORE writing so a single atomic write both
        # lands the new entry and drops the oldest entries over the cap.
        pruned = _prune_conv_bins(ledger, current_base=base_name)
        if pruned is not None:
            ledger = pruned
        _write_ledger(api_base, preset, ledger)
        recorded = await _record_post_task(
            api_base, preset, conversation_id, base_name,
            slot_target=slot.get("id"), api_key=api_key,
        )
        log.info(
            "slotcache: saved %s (%d tokens, %d bytes) for conv %s%s",
            bin_name,
            n_saved,
            entry["n_written"],
            conversation_id,
            f" id_task={recorded['id_task']}" if recorded else "",
        )


async def _record_post_task(
    api_base: str, preset: str, conversation_id: int, prompt_key: str | None,
    slot_target: int | None = None, api_key: str | None = None,
) -> dict | None:
    """Re-probe after a save/restore/prefill and store the volatile
    fingerprint for this conversation. Best-effort: a failed re-probe
    leaves no record, so the next gate treats the slot as cold
    (conservative). prompt_key pins the record to the prompt head it was
    built from (issue #557 review).

    #1148: ``slot_target`` is the slot the just-finished action targeted
    (the conversation's desk). The record carries it so the NEXT gate's
    probe selects the same desk (in-process memory, boot-trusted)
    instead of falling back to biggest-desk on every turn.

    #1305: the re-probe is pin-aware - when the action targeted a desk,
    the pin names that desk and the re-probe must select the SAME desk
    (an explicit slot_target wins over the pin below, exactly like the
    in-process memory does), so the record and the pin can never
    disagree about the conversation's home."""
    probed = await _probe(
        api_base, preset, api_key=api_key, conversation_id=conversation_id,
    )
    if probed is None:
        # Keep any prior record: popping it discarded the hotness
        # bookkeeping for this conversation. A stale record is harmless -
        # the hot-check requires boot+id_task equality, which a dead child
        # cannot satisfy.
        return None
    models_entry, slot, _slots_snapshot = probed
    # #1148 review round 2: an explicit slot_target must be OBSERVED on
    # the same child before the record publishes its fingerprint. The
    # re-probe's own selection can differ from the target (the target
    # went busy and _select_slot fell back to another idle desk), and a
    # record mixing one slot's id_task with another slot's id would send
    # the next gate to the wrong desk. When the target is not in the
    # snapshot, keep the prior record (the next gate treats the slot as
    # cold - conservative, never wrong).
    if slot_target is not None:
        target = next(
            (s for s in _slots_snapshot if s.get("id") == slot_target), None
        )
        if target is None:
            log.info(
                "slotcache: target slot %s not observable at re-probe - "
                "keeping the prior record for conv %s (#1148)",
                slot_target, conversation_id,
            )
            return None
        # The task id and the slot id must come from the SAME desk:
        # publish the target's own observation, never the re-probe's
        # selection (which can fall back to another idle desk while the
        # target went busy between the action and this re-probe).
        slot = target
    boot = boot_fingerprint(models_entry)
    key = _state_key(api_base, preset)
    prev = _SLOT_STATE.get(key) or {}
    if (
        prev.get("boot")
        and boot != prev.get("boot")
        and prompt_key is not None
    ):
        # #971 review: the child reloaded between the save/restore and
        # this re-probe. Publishing the replacement child's fingerprint
        # under the conversation's prompt_key would make the NEXT gate's
        # hot-check match while the restored prefix is gone - the turn
        # would skip restoration and lose checkpoint reuse. Invalidate
        # hotness instead: the record keeps the OLD boot, so the hot-check
        # (which requires boot equality) fails and the gate restores the
        # conv bin under the new child. Same-child refreshes are valid
        # and keep their fresh id_task.
        log.info(
            "slotcache: child changed under conv %s (%s -> %s); "
            "invalidating hotness instead of refreshing",
            conversation_id, prev.get("boot"), boot,
        )
        return None
    record = {
        "boot": boot,
        "conversation_id": conversation_id,
        "id_task": slot.get("id_task"),
        "prompt_key": prompt_key,
        # #1148: the conversation's desk, for the next gate's probe.
        # An explicit action target wins - and it was verified to be the
        # observed slot above, so id_task and slot come from the same
        # desk; otherwise the re-probe's own selection.
        "slot": slot_target if slot_target is not None else slot.get("id"),
    }
    _SLOT_STATE[key] = record
    # Round 8 (#1148 review): the record's desk is ALSO persisted in
    # the LEDGER as a kind=turn entry (file conv-<id>.bin, slot_target
    # set). The in-process record dies with the worker; the flush needs
    # the desk the main completion ran on even after a restart, and
    # _record_slot() reads exactly this shape. A pre-round-8 entry
    # without slot_target simply never corroborates (the flush retains
    # the previous checkpoint instead of overwriting it).
    # Only a CHECKPOINT record (a prompt head, not None) earns a ledger
    # desk record: a bootstrap skip publishes prompt_key=None, and
    # banking that would name the wrong desk for the next bootstrap.
    if slot_target is not None and prompt_key is not None:
        try:
            # Issue #1349 review: the STRICT read - a failed read (None)
            # skips the write like the empty reread does.
            ledger = _read_ledger_strict(api_base, preset)
            if ledger is None or not ledger:
                # #1349: same contract as the flush path - a failed
                # reread returns {} and writing from it would REPLACE
                # the file, erasing the pins and bins it still holds.
                log.warning(
                    "slotcache: ledger reread for conv %s came back "
                    "empty - skipping the post-task record write so "
                    "the on-disk ledger (pins and bins included) is "
                    "not replaced",
                    conversation_id,
                )
                return record
            records = ledger.get("records")
            if not isinstance(records, dict):
                records = {}
            records[str(conversation_id)] = {
                "boot": boot,
                "slot_target": slot_target,
                "id_task_at_save": slot.get("id_task"),
                "prompt_key": prompt_key,
                "ts": time.time(),
            }
            ledger["records"] = records
            _write_ledger(api_base, preset, ledger)
        except OSError as e:  # noqa: BLE001 - best-effort, never fatal
            log.warning("slotcache: slot_target ledger write failed: %s", e)
    return record
