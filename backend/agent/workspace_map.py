"""Issue #1353: the workspace map — a live symbol map of the checkout.

Agents re-read whole files to re-derive structure they could have been told
once (the recorded incident: conv 1810 burned 107k of a 109k window in a
near-full-context re-read loop). This module builds a deterministic static
map of the workspace — per-file definitions with signatures plus a cheap
cross-file reference count — and exposes it two ways:

- the ``workspace_map`` tool: a ranked, filtered view on demand (the agent
  passes a pattern and a token budget);
- an optional prompt fragment (~200 tokens, OFF by default, one config
  flag: ``workspace_map.fragment_enabled``): top-level layout plus the
  highest-ranked symbols, so agents know where things live before the
  first tool call.

Design rulings recorded on the issue (2026-12-30 owner adoption):
1. fragment default OFF until measured;
2. budgets: 1500 tokens (tool default) / ~200 tokens (fragment cap);
3. sub-agents get the TOOL only — the fragment never rides a sub-agent
   prompt (fixed tax on short-lived runs);
4. dirty flags are advisory text only;
5. tree-sitter grammars are opportunistic — the regex fallback is a
   first-class path (the any-workspace standard, #820): a workspace with
   zero supported languages still gets a coarse map, never an error.

Boundaries (ADR-0026 discipline): no embeddings, no semantic search, no
LSP, no background daemon, no remote-workspace cache in v1 — the tool
answers "remote workspaces are not mapped" instead of building a second
cache across the exec channel. The map is workspace-local state under the
app data dir (never inside the checkout, never committed), keyed by
workspace path; deleting the cache file reverts to cold-build-on-next-call.

Failure posture: the tool never raises. A parse crash skips one file with
a count in the header; git unavailable omits dirty flags; a stale cache is
served and rebuilt after answering (a turn is never blocked on a build);
concurrent callers share one in-flight rebuild per workspace.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

log = logging.getLogger(__name__)

WORKSPACE_MAP_TOOL = "workspace_map"

# ---------------------------------------------------------------------------
# config seams
# ---------------------------------------------------------------------------

FRAGMENT_CONFIG_KEY = "workspace_map"
FRAGMENT_ENABLED_KEY = "fragment_enabled"

# Token budgets (issue Q2 ruling: ship these defaults, let the #1355
# ledger price them later).
DEFAULT_TOKEN_BUDGET = 1500
FRAGMENT_TOKEN_CAP = 200

# Cheap token estimate: ~4 chars/token. No tokenizer dependency.
_CHARS_PER_TOKEN = 4

# Cache freshness for the dirty flags: one `git status --porcelain` per
# refresh at most (#1108 poll-cadence discipline — one git process per
# refresh, not per file).
_DIRTY_CACHE_SECONDS = 5.0

# ---------------------------------------------------------------------------
# language support
# ---------------------------------------------------------------------------

# Extension -> (tree-sitter language name, language). tree-sitter is an
# opportunistic dependency (#1353 Q5 ruling): when it or a grammar is
# absent the regex path carries the language, coarser but honest.
_LANG_BY_EXT: dict[str, tuple[str, object]] = {
    ".py": ("python", None),
    ".ts": ("typescript", None),
    ".tsx": ("tsx", None),
    ".js": ("javascript", None),
    ".jsx": ("javascript", None),
}


def _load_ts_language(name: str):
    """Opportunistic tree-sitter grammar load. Returns the language object
    or None (regex fallback). Never raises."""
    try:
        import tree_sitter_python  # type: ignore
        import tree_sitter_typescript  # type: ignore
        import tree_sitter_javascript  # type: ignore

        lang = {
            "python": tree_sitter_python.language(),
            "typescript": tree_sitter_typescript.language_typescript(),
            "tsx": tree_sitter_typescript.language_tsx(),
            "javascript": tree_sitter_javascript.language(),
        }.get(name)
        if lang is None:
            return None
        import tree_sitter  # type: ignore

        return tree_sitter.Language(lang)
    except Exception:  # noqa: BLE001 — opportunistic by design
        return None


# Regex fallback: common definition shapes per language family.
# Each entry: (definition regex, signature regex, kind). The first match
# on a line wins; the signature is the trimmed line itself (bounded).
_FALLBACK_PATTERNS: dict[str, list[tuple[str, str]]] = {
    "python": [
        (r"^\s*class\s+([A-Za-z_]\w*)\s*[(:]", "class"),
        (r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", "def"),
    ],
    # TS/JS share the shape family; tsx/jsx ride javascript's patterns.
    "_tslike": [
        (r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?"
         r"class\s+([A-Za-z_]\w*)", "class"),
        (r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*"
         r"([A-Za-z_]\w*)\s*\(", "def"),
        (r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*[:=]\s*"
         r"(?:async\s*)?(?:function|\([^)]*\)\s*=>)", "def"),
    ],
}

# Directories that are dependency/cache stores, not user work — the same
# discipline file_changes uses (# outer-YCode incident: walking a package
# cache froze the backend).
_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".pnpm-store", ".venv", "venv", "__pycache__",
    ".cache", ".npm", ".yarn", "target", "dist-cache", ".tox", ".mypy_cache",
    ".pytest_cache", ".gradle", ".idea", ".vscode-server", "vendor",
    ".next", ".nuxt", "build", "coverage", ".turbo",
})

# Per-file read cap: a "source" file larger than this contributes nothing
# useful to a symbol map (minified bundles, generated blobs).
_MAX_FILE_BYTES = 1_000_000

# Hard ceiling on indexed files — a pathological tree must not stall the
# build (bounded work; the header reports truncation honestly).
_MAX_FILES = 20_000

# Signature line cap in rendered output.
_MAX_SIG_CHARS = 160


# ---------------------------------------------------------------------------
# cache location
# ---------------------------------------------------------------------------

def _data_dir() -> Path:
    """App data dir: mirrors backend.db.database._default_data_dir — dev
    runs keep the cache under backend/data/, frozen builds under
    ~/.yaah. YAAH_DB_PATH (tests) redirects it to a throwaway dir."""
    env = os.environ.get("YAAH_DB_PATH")
    if env:
        return Path(env).parent
    if getattr(sys, "frozen", False):
        home = Path.home() / ".yaah"
        home.mkdir(parents=True, exist_ok=True)
        return home
    return Path(__file__).resolve().parent.parent / "data"


def cache_path(workspace: str) -> Path:
    """One cache file per workspace under the app data dir, keyed by the
    RESOLVED workspace path — never inside the checkout, never committed.
    Resolve before hashing: Windows hands out 8.3 short paths
    (ADMINI~1-style) that resolve to the long form, and two spellings of
    one directory must share ONE cache.
    Deleting it reverts to cold-build-on-next-call."""
    ws = (workspace or "").strip() or "."
    try:
        resolved = str(Path(ws).resolve())
    except OSError:
        resolved = ws
    key = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:16]
    return _data_dir() / "workspace-map" / f"{key}.json"


# ---------------------------------------------------------------------------
# map building
# ---------------------------------------------------------------------------

def _walk_source_files(root: Path) -> list[Path]:
    """Walk the checkout for indexable files, skipping dependency/cache
    stores and symlinks. Bounded by _MAX_FILES."""
    files: list[Path] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        base = Path(current)
        for name in sorted(names):
            path = base / name
            if path.suffix in _LANG_BY_EXT or (
                not path.suffix and name in ("Dockerfile",)
            ):
                try:
                    if path.is_symlink() or path.stat().st_size > _MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                files.append(path)
                if len(files) >= _MAX_FILES:
                    return files
    return files


def _definitions_regex(text: str, family: str) -> list[dict]:
    """Coarse definition pass: one regex family per language shape."""
    defs: list[dict] = []
    patterns = _FALLBACK_PATTERNS[family]
    for line in text.splitlines():
        for pattern, kind in patterns:
            m = re.match(pattern, line)
            if m:
                sig = line.strip()
                if len(sig) > _MAX_SIG_CHARS:
                    sig = sig[:_MAX_SIG_CHARS]
                defs.append({
                    "name": m.group(1),
                    "kind": kind,
                    "signature": sig,
                    "line": 1,  # line numbers are unreliable across the
                    # regex/TS split; the tool reports signatures, not rows
                })
                break
    return defs


def _definitions_tree_sitter(text: str, lang_name: str) -> list[dict] | None:
    """tree-sitter tags-style extraction. Returns None when the grammar is
    unavailable (caller falls back to regex) or the parse fails."""
    lang = _load_ts_language(lang_name)
    if lang is None:
        return None
    try:
        import tree_sitter  # type: ignore

        parser = tree_sitter.Parser(lang)
        tree = parser.parse(text.encode("utf-8", errors="replace"))
        defs: list[dict] = []

        def _kind(node) -> str:
            t = node.type
            if t in ("function_definition", "function_declaration",
                     "generator_function_declaration",
                     "arrow_function", "method_definition"):
                return "def"
            if t in ("class_definition", "class_declaration"):
                return "class"
            if t == "interface_declaration":
                return "interface"
            return ""

        def _name(node):
            # #1428 review: declaration-specific name fields first.
            # TS class/interface names are type_identifier nodes — the
            # identifier-only scan dropped them; and for an assigned
            # arrow function ('const Scheduler = (job) => job') the
            # first identifier child is the BODY parameter, not the
            # declared name — the enclosing variable declarator carries it.
            for field in ("name", "type"):
                child = node.child_by_field_name(field)
                if child is not None:
                    return child.text.decode("utf-8", errors="replace")
            for child in node.children:
                if child.type == "identifier":
                    return child.text.decode("utf-8", errors="replace")
            return None

        stack = list(tree.root_node.children)
        lines = text.splitlines()

        def _arrow_name(node):
            # #1428 review: 'const Scheduler = (job) => ...' names the
            # declaration through the variable declarator, not the
            # arrow body.
            parent = node.parent
            if parent is not None and parent.type == "variable_declarator":
                return _name(parent)
            return None

        while stack:
            node = stack.pop()
            kind = _kind(node)
            if kind:
                # #1428 review: an arrow function's declared name lives on
                # the enclosing variable declarator ('const Scheduler =
                # (job) => ...'). The generic _name scan finds the BODY
                # parameter ('job') first - an identifier child - and the
                # declarator path never ran. Arrow functions name ONLY
                # through the declarator; a genuinely anonymous arrow has
                # no declaration name to find.
                if node.type == "arrow_function":
                    name = _arrow_name(node)
                else:
                    name = _name(node)
                if name:
                    start = node.start_point[0]
                    sig = ""
                    if 0 <= start < len(lines):
                        sig = lines[start].strip()
                        if len(sig) > _MAX_SIG_CHARS:
                            sig = sig[:_MAX_SIG_CHARS]
                    defs.append({
                        "name": name,
                        "kind": kind,
                        "signature": sig,
                        "line": start + 1,
                    })
                # Descend into the body too: methods/classes nest.
                stack.extend(node.children)
            else:
                stack.extend(node.children)
        return defs
    except Exception:  # noqa: BLE001 — pathological file: caller skips it
        return None


def _index_file(root: Path, path: Path) -> dict | None:
    """One file's index entry, or None when the file must be skipped
    (oversize read, parse crash). Never raises."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        # #1428 review: the metadata read rides the SAME per-file guard
        # - a file deleted between read and stat must skip the file,
        # not abort the whole build.
        mtime = int(path.stat().st_mtime)
    except OSError:
        return None
    rel = path.relative_to(root).as_posix()
    ext = path.suffix.lower()
    lang_name, _ = _LANG_BY_EXT.get(ext, ("", None))
    family = "python" if ext == ".py" else "_tslike"
    defs: list[dict] | None = None
    if lang_name:
        defs = _definitions_tree_sitter(text, lang_name)
    if defs is None:
        defs = _definitions_regex(text, family)
    return {
        "path": rel,
        "lang": lang_name or family,
        "symbols": defs,
        "size": len(text),
        "mtime": mtime,
    }


def _reference_counts(root: Path, files: list[dict]) -> dict[str, int]:
    """Cheap cross-file reference count: for each file, count how many
    occurrences of OTHER files' symbol names appear in its text. Degree
    count, not PageRank (v1 ruling — no graph library). Bounded: names
    longer than 2 chars only (avoid matching 'a', 'if', ...)."""
    # Cheap scan, linear in source text: every indexed file's text feeds
    # ONE pass; each occurrence of a known symbol name credits the name's
    # OWNING file. Inverted index (name -> owner file) keeps it O(total
    # text), not O(files^2); a name defined in several files is dropped
    # (ambiguous, no signal).
    owner: dict[str, str] = {}
    ambiguous: set[str] = set()
    for f in files:
        for s in f["symbols"]:
            name = s["name"]
            if len(name) <= 2:
                continue
            if name in owner and owner[name] != f["path"]:
                ambiguous.add(name)
            owner[name] = f["path"]
    for name in ambiguous:
        owner.pop(name, None)
    counts = {f["path"]: 0 for f in files}
    pattern = re.compile(
        r"[A-Za-z_]\w*" if owner else r"(?!x)x"
    )
    for f in files:
        try:
            text = (root / f["path"]).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            continue
        own = f["path"]
        for match in pattern.finditer(text):
            hit = owner.get(match.group(0))
            if hit is not None and hit != own:
                counts[hit] += 1
    return counts


def _build_map(root: Path) -> dict:
    """Full deterministic build. Never raises: per-file failures skip with
    a count; the map always returns."""
    started = time.time()
    skipped = 0
    files: list[dict] = []
    source_paths = _walk_source_files(root)
    for path in source_paths:
        entry = _index_file(root, path)
        if entry is None:
            skipped += 1
            continue
        files.append(entry)
    refs = _reference_counts(root, files)
    for f in files:
        f["refs"] = refs.get(f["path"], 0)
    files.sort(key=lambda f: (-f["refs"], -len(f["symbols"]), f["path"]))
    total_symbols = sum(len(f["symbols"]) for f in files)
    return {
        "version": 1,
        # #1428 review: the build START time, not completion - a file
        # edited mid-build must look newer than the boundary, or the
        # edit stays undetected until the next invalidation.
        "built_at": started,
        "root": str(root),
        "files": files,
        "total_symbols": total_symbols,
        "skipped": skipped,
        "truncated": len(source_paths) >= _MAX_FILES,
    }


def _git_exe() -> str:
    from backend.agent.gitproc import git_exe

    return git_exe()


def _head_sha(root: Path) -> str | None:
    """HEAD sha for cache invalidation. None when git is unavailable or
    the folder is not a repo (the filesystem fork — same as
    file_changes.snapshot_workspace)."""
    import subprocess

    try:
        kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        out = subprocess.run(
            [_git_exe(), "rev-parse", "HEAD"],
            cwd=str(root), capture_output=True, timeout=10, **kwargs,
        )
        if out.returncode == 0:
            return out.stdout.decode().strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _git_root(root: Path) -> Path | None:
    """The git toplevel containing `root`, or None outside a repo.
    `workspace_root` accepts any directory (a subdirectory workspace is
    legal); porcelain status still reports paths from the toplevel, so
    the membership check needs the offset (#1428 review)."""
    import subprocess

    try:
        kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        out = subprocess.run(
            [_git_exe(), "rev-parse", "--show-toplevel"],
            cwd=str(root), capture_output=True, timeout=10, **kwargs,
        )
        if out.returncode == 0:
            return Path(out.stdout.decode("utf-8", errors="replace").strip())
    except Exception:  # noqa: BLE001
        pass
    return None


# #1428 review: the dirty cache lives OUTSIDE the per-request map dict -
# get_map loads a fresh dict from disk on every warm call, so a cache
# entry written into it never survived the request and the configured
# interval never helped across calls. Workspace-keyed, in-process.
_DIRTY_CACHE: dict[str, dict] = {}


def _dirty_files(root: Path) -> set[str]:
    """Advisory dirty flags (Q4 ruling: text only). One
    `git status --porcelain` per refresh, cached for
    _DIRTY_CACHE_SECONDS (#1108 cadence discipline) in a workspace-keyed
    cache shared across requests. Empty set when git is unavailable or
    the folder is not a repo — flags omitted, map still builds."""
    now = time.time()
    key = str(root)
    dirty_cache = _DIRTY_CACHE.get(key)
    if (
        dirty_cache
        and now - dirty_cache.get("at", 0) < _DIRTY_CACHE_SECONDS
    ):
        return set(dirty_cache.get("paths", []))
    import subprocess

    try:
        kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        out = subprocess.run(
            # #1428 review: -z (NUL-delimited) + --untracked-files=all.
            # Default porcelain collapses an untracked directory to one
            # "?? newpkg/" entry (the membership check then misses
            # newpkg/fresh.py), splits rename payloads on a literal
            # " -> " that may be part of a filename, and quote-escapes
            # non-ASCII names. -z removes all three failure modes.
            [_git_exe(), "status", "--porcelain", "-z",
             "--untracked-files=all"],
            cwd=str(root), capture_output=True, timeout=30, **kwargs,
        )
        if out.returncode != 0:
            return set()
        # #1428 review: convert to the SELECTED workspace's coordinate
        # system - porcelain reports paths from the git toplevel, but the
        # map keys files relative to workspace_root (a subdirectory
        # workspace stores "normal.py" while status says "pkg/normal.py".
        # Paths outside the workspace are discarded.
        top = _git_root(root)
        prefix = ""
        if top is not None:
            try:
                prefix = root.resolve().relative_to(top.resolve()).as_posix()
                prefix = "" if prefix == "." else prefix.rstrip("/") + "/"
            except ValueError:
                prefix = ""
        paths: set[str] = set()

        def _inside(payload: str) -> str | None:
            """Workspace-relative form of a toplevel-relative path, or
            None when the path is outside the selected workspace."""
            if prefix:
                if not payload.startswith(prefix):
                    return None  # outside the selected workspace
                payload = payload[len(prefix):]
            return payload or None

        fields = out.stdout.decode("utf-8", errors="replace").split("\0")
        i = 0
        while i < len(fields):
            entry = fields[i]
            if not entry:
                i += 1
                continue
            # porcelain v1 -z: "XY PATH". A rename/copy is "XY NEW" NUL
            # "OLD" - the SOURCE field carries NO "XY " prefix, so slicing
            # it like a status entry mangles it ("pkg/old.py" -> "/old.py")
            # and the mangled path never matches the map's keys: the
            # renamed-away path stayed silently unflagged. Consume the
            # source field as part of the record (#1428 review).
            status = entry[:2]
            payload = _inside(entry[3:])
            if payload:
                paths.add(payload)
            if status.startswith(("R", "C")) and i + 1 < len(fields):
                source = _inside(fields[i + 1])
                if source:
                    paths.add(source)
                i += 1
            i += 1
        _DIRTY_CACHE[key] = {"at": now, "paths": sorted(paths)}
        return paths
    except Exception:  # noqa: BLE001 — no git: flags omitted, map builds
        return set()


# ---------------------------------------------------------------------------
# cache: lazy rebuild, shared in-flight builds
# ---------------------------------------------------------------------------

_INFLIGHT: dict[str, asyncio.Task] = {}


def _load_cache(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == 1:
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _needs_rebuild(root: Path, cache: dict | None) -> bool:
    """Cheap invalidation: HEAD change, or any indexed file's mtime newer
    than the cache's build time. No expiry beyond invalidation."""
    if cache is None:
        return True
    built_at = cache.get("built_at", 0)
    if not built_at:
        return True
    head = _head_sha(root)
    if head is not None and cache.get("head") != head:
        # HEAD moved: only rebuild when the working tree also changed —
        # a checkout with no dirty files keeps the (still valid) map.
        return True
    # #1428 review: EVERY indexed file is probed - a bounded prefix
    # permanently excluded lower-ranked files from invalidation (the
    # cache is sorted by reference count, not mtime). The stat calls
    # run on the request path via to_thread in get_map (finding: warm
    # path off the event loop).
    for f in cache.get("files", []):
        try:
            mtime = (root / f["path"]).stat().st_mtime
        except OSError:
            return True  # file gone/renamed: rebuild
        if mtime > built_at:
            return True
    # #1428 review: newly added source files invalidate too - a walk
    # is O(entries) with no reads, bounded by the same _MAX_FILES cap.
    indexed = {f["path"] for f in cache.get("files", [])}
    for path in _walk_source_files(root):
        if path.relative_to(root).as_posix() not in indexed:
            return True
    return False


async def get_map(workspace: str, rebuild: bool = False) -> tuple[dict, bool]:
    """Return (map, was_rebuilt). Serves a stale map and rebuilds after
    answering when the cache is stale and `rebuild` allows it; a turn is
    never blocked on a cold build beyond the first call for a workspace.

    Concurrent callers share ONE in-flight build per workspace (acceptance
    criterion 6): a second caller awaits the same task."""
    from backend.agent import remote as remote_mod

    if remote_mod.parse_ns(workspace) is not None:
        # v1 boundary: a remote workspace's map question belongs to the
        # remote host's checkout; no second cache across the exec channel.
        return ({"remote": True}, False)
    if remote_mod.get_remote() is not None:
        # #1428 review: the LEGACY route. With an active legacy connection
        # and an unnamespaced workspace, execute_tool forwards the ordinary
        # file tools to that host — the same target decision the file
        # tools make. Mapping the client's own directory (or its home for
        # an empty workspace) would answer a remote question with client
        # bytes; the honest answer is the same unsupported one.
        return ({"remote": True}, False)
    from backend.agent import tools as tools_mod

    root = tools_mod.workspace_root(workspace)
    key = str(root)
    path = cache_path(key)
    cache = None if rebuild else _load_cache(path)
    # #1428 review: cache validation (HEAD sha + per-file stat +
    # source walk) is synchronous git/filesystem work - off the
    # serving loop like the rest of the warm path.
    stale = await asyncio.to_thread(_needs_rebuild, root, cache)
    if stale and cache is not None:
        # #1428 review: stale-while-rebuild — serve the loaded cache
        # IMMEDIATELY and let the shared in-flight task refresh it in the
        # background. Awaiting the full rebuild here made every caller wait
        # for a cold-ish build even with a readable cache on disk — the
        # docstring's own contract ("serves a stale map and rebuilds after
        # answering"). The task is still shared per workspace.
        existing = _INFLIGHT.get(key)
        if existing is None:
            existing = asyncio.ensure_future(_rebuild_async(root, path))
            _INFLIGHT[key] = existing
            existing.add_done_callback(lambda _t, k=key: _INFLIGHT.pop(k, None))
        return cache, False
    if stale:
        # Cold cache (or explicit rebuild): the first caller for a
        # workspace waits for the build — shared by concurrent callers.
        existing = _INFLIGHT.get(key)
        if existing is None:
            existing = asyncio.ensure_future(_rebuild_async(root, path))
            _INFLIGHT[key] = existing
            existing.add_done_callback(lambda _t, k=key: _INFLIGHT.pop(k, None))
        try:
            cache = await asyncio.shield(existing)
            return cache, True
        except Exception as e:  # noqa: BLE001 — build crash: serve honest
            log.warning("workspace_map build failed: %s", e)
            stale_cache = _load_cache(path)
            return (stale_cache or {"empty": True, "skipped": 0}), False
    return cache or {"empty": True}, False


async def _rebuild_async(root: Path, path: Path) -> dict:
    """One rebuild off the event loop (thread pool), written atomically."""
    return await asyncio.to_thread(_rebuild_sync, root, path)


def _rebuild_sync(root: Path, path: Path | None = None) -> dict:
    """Synchronous rebuild + atomic cache write. The async twin runs this
    in a thread; the prompt-manifest harness calls it directly (off the
    render path) so a wsmap combo's fragment serves real bytes, not an
    honestly-empty cold cache."""
    m = _build_map(root)
    try:
        head = _head_sha(root)
        if head:
            m["head"] = head
    except Exception:  # noqa: BLE001
        pass
    if path is None:
        path = cache_path(str(root))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(m), encoding="utf-8")
    tmp.replace(path)
    return m


# ---------------------------------------------------------------------------
# rendering (tool output + prompt fragment share the rank order)
# ---------------------------------------------------------------------------

def _matches(rel: str, pattern: str | None) -> bool:
    """Pattern match against the path and its parts: substring, glob, or
    bare symbol-name match (a pattern like 'scheduler' hits files whose
    name contains it)."""
    if not pattern:
        return True
    p = pattern.strip()
    if not p:
        return True
    if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, f"*{p}*"):
        return True
    if any(fnmatch.fnmatch(part, p) for part in rel.split("/")):
        return True
    return p.lower() in rel.lower()


def render_tool_result(map_: dict, pattern: str | None,
                       budget: int, dirty: set[str]) -> dict:
    """Ranked, filtered view within the token budget, with the freshness
    header ('N files, M symbols, map age: X')."""
    files = map_.get("files", [])
    if map_.get("empty") or map_.get("remote"):
        return {"info": "no symbol data for this workspace"}
    if not files:
        # #1428 review: a successful build over a folder whose files
        # use no supported language leaves files=[] without the
        # empty flag (the walker filters unsupported extensions), so
        # the coarse fallback answer runs here too - the SAME shape
        # the cold empty-flag fallback uses (info + a bounded file
        # listing), not a bare info. The two cases stay
        # distinguishable: a genuinely empty folder says so; a folder
        # with only unsupported-language files lists what is there.
        root = Path(map_["root"]) if map_.get("root") else None
        names: list[str] = []
        if root and root.exists():
            try:
                names = sorted(p.name for p in root.iterdir())
            except OSError:
                names = []
        # #1428 review: dotfiles are skipped from the LISTING, not from
        # the emptiness verdict - a workspace containing only dotfiles
        # (e.g. just .env) is not genuinely empty; it gets an honest
        # hidden-files answer instead of "the workspace is empty".
        visible = [n for n in names if not n.startswith(".")]
        if not names:
            return {"info": "no symbol data: the workspace is empty"}
        listing = visible[:40]
        if not listing:
            return {
                "info": (
                    "no symbol data: the workspace has only hidden or "
                    "unsupported files; read them directly"
                )
            }
        out = {
            "info": "no symbol data; file list follows",
            "files": listing,
        }
        while out["files"] and len(json.dumps(out)) > budget * _CHARS_PER_TOKEN:
            out["files"].pop()
        return out
    selected: list[tuple[dict, list[dict]]] = []
    used = 0
    header = (
        f"{len(files)} files, {map_.get('total_symbols', 0)} symbols, "
        f"map age: {int(time.time() - map_.get('built_at', time.time()))}s"
    )
    if map_.get("skipped"):
        header += f", {map_['skipped']} file(s) skipped: parse error"
    if map_.get("truncated"):
        header += ", tree truncated at file cap"
    used += len(header) // _CHARS_PER_TOKEN
    # Pattern matches paths AND symbol names AND reference text:
    # "Scheduler" surfaces the definition file AND the files whose text
    # references the name (the issue's scene: one call answers "where
    # defined, who calls it"). Reference hits need the file contents,
    # read once here (bounded by the map's own file set).
    p_lower = (pattern or "").strip().lower()
    ref_contents: dict[str, str] = {}
    root = Path(map_["root"]) if map_.get("root") else None

    def _sym_matches(name: str) -> bool:
        # #1428 review: the schema advertises name patterns for symbols
        # too ('git*'), so symbol names get the same glob semantics as
        # paths —  plain names keep substring matching.
        if not p_lower:
            return False
        n_lower = name.lower()
        return (
            fnmatch.fnmatch(n_lower, p_lower)
            or fnmatch.fnmatch(n_lower, f"*{p_lower}*")
            or p_lower in n_lower
        )

    def _file_matches(f: dict) -> bool:
        if _matches(f["path"], pattern):
            return True
        if any(_sym_matches(s["name"]) for s in f["symbols"]):
            return True
        if not p_lower:
            return False
        if root is not None:
            text = ref_contents.get(f["path"])
            if text is None:
                try:
                    text = (root / f["path"]).read_text(
                        encoding="utf-8", errors="replace"
                    )
                    ref_contents[f["path"]] = text
                except OSError:
                    text = ""
            return p_lower in text.lower()
        return False

    matched = [f for f in files if _file_matches(f)]
    # #1428 review: matching symbols are selected BEFORE the per-file
    # signature cap —  a file whose 13th function matched the query no longer returns only
    # the other 12; remaining capacity fills with the rest. Reference-
    # only matches still return the containing file without displacing a
    # directly requested definition.
    def _sigs_for(f: dict) -> list[str]:
        syms = f["symbols"]
        matching = [
            s["signature"] for s in syms if _sym_matches(s["name"])
        ]
        rest = [
            s["signature"] for s in syms
            if not _sym_matches(s["name"]) and s["signature"]
            not in matching
        ]
        ordered = matching + rest
        return ordered[:12]

    # #1428 review: the serialized envelope costs budget too —  JSON keys, separators and per-entry fields are real bytes the model
    # reads. ~90 chars per entry + a fixed envelope overhead.
    _ENVELOPE_CHARS = 120
    _ENTRY_OVERHEAD_CHARS = 90
    used += _ENVELOPE_CHARS // _CHARS_PER_TOKEN
    for f in matched:
        block = f"{f['path']} ({f['lang']})"
        if f["path"] in dirty:
            block += " [dirty]"
        if f.get("refs"):
            block += f" [referenced by {f['refs']}]"
        sigs = _sigs_for(f)
        # #1428 review: the budget measures the SERIALIZED form - JSON
        # escaping inflates both the signatures (backslashes, quotes) and
        # the path block (a non-ASCII path serializes as \uXXXX, six
        # characters per character); the raw counts let an escape-heavy
        # result sail over the budget's character cap.
        cost = (
            len(json.dumps(block))
            + sum(len(json.dumps(s)) for s in sigs)
            + _ENTRY_OVERHEAD_CHARS
        ) // _CHARS_PER_TOKEN
        # #1428 review: the budget binds the FIRST entry too —  an oversized first file no longer rides in for free (its signatures
        # are trimmed to what fits before the entry is dropped).
        if used + cost > budget:
            room = (budget - used) * _CHARS_PER_TOKEN
            if selected or room <= 0:
                break
            fixed = len(json.dumps(block)) + _ENTRY_OVERHEAD_CHARS
            if room <= fixed:
                break
            keep = max(1, room - fixed)
            sigs = [s[:keep] for s in sigs[:1]] if sigs else []
            cost = (len(json.dumps(block))
                    + sum(len(json.dumps(s)) for s in sigs)
                    + _ENTRY_OVERHEAD_CHARS) // _CHARS_PER_TOKEN
            if used + cost > budget:
                break
        used += cost
        selected.append((f, sigs))
    out = {
        "header": header,
        "matched_files": len(matched),
        "files": [
            {
                "path": f["path"],
                "lang": f["lang"],
                "dirty": f["path"] in dirty,
                "referenced_by": f.get("refs", 0),
                "signatures": sigs,
            }
            for f, sigs in selected
        ],
    }
    # #1428 review (round 2): the budget is a bound on the SERIALIZED
    # result, not an estimate. The per-entry cost model (fixed overhead +
    # integer division) can still undercount the real json.dumps by a few
    # characters (measured: 6005 chars against a 6000-char cap at budget
    # 1500), so the assembled result is measured and the tail entries are
    # dropped until the serialization fits the cap.
    _cap_chars = budget * _CHARS_PER_TOKEN
    while out["files"] and len(json.dumps(out)) > _cap_chars:
        out["files"].pop()


    if not selected:
        # #1428 review: the pattern echo is bounded - an unbounded echo
        # serialized the no-match result far over the budget's character
        # cap (a 5000-character pattern produced a 5076-character info at
        # budget 200).
        echo = (pattern or "").strip()
        # Leave room for the info wrapper + the envelope around it: the
        # echo itself gets at most half the budget's characters.
        cap = max(64, budget * _CHARS_PER_TOKEN // 2)
        if len(echo) > cap:
            echo = echo[: cap - 1] + "\u2026"
        info = (
            f"no files matched {echo!r} (or the workspace has no "
            "symbol data); file list follows" if pattern
            else "no symbol data; the workspace has no known-language files"
        )
        # #1428 review: the bound runs on the SERIALIZED info, not the
        # character count. The cap counts characters before json
        # escaping, and a non-ASCII echo escapes to \uXXXX - six
        # characters per code point - so a 5000-character CJK pattern
        # produced a 2575-char serialized info at budget 200, over the
        # 800-char cap. Trim the echoed pattern until the serialized
        # info fits the cap even when no files matched.
        if pattern:
            while len(json.dumps(info)) > cap and echo:
                echo = echo[: max(0, len(echo) - 8)]
                info = (
                    f"no files matched {echo!r} (or the workspace has "
                    "no symbol data); file list follows"
                )
        out["info"] = info
    return out


def _schedule_warm(root) -> None:
    """Schedule the shared, non-blocking cache build for a workspace
    (#1428 review). Fire-and-forget on the per-workspace _INFLIGHT task;
    never blocks the caller, never raises into the prompt path."""
    try:
        key = str(root)
        path = cache_path(key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no serving loop (sync caller/test): nothing to warm
        existing = _INFLIGHT.get(key)
        if existing is None or existing.done():
            existing = loop.create_task(_rebuild_async(root, path))
            _INFLIGHT[key] = existing
            existing.add_done_callback(
                lambda _t, k=key: _INFLIGHT.pop(k, None))
    except Exception:  # noqa: BLE001 — warming must never break a turn
        pass


def _cache_stale(root, cache: dict) -> bool:
    """Cheap synchronous staleness probe for the fragment path — an
    OPTIMISTIC first-pass check only (mtime probe, no HEAD sha, no walk).
    It can MISS staleness (HEAD moves, new files), which is safe for a
    prompt fragment: one slightly stale turn costs nothing, and the
    async twin's off-loop re-check (_needs_rebuild) catches every miss
    within the same turn. Never raises."""
    try:
        built_at = cache.get("built_at", 0)
        if not built_at:
            return True
        for f in cache.get("files", []):
            try:
                if (root / f["path"]).stat().st_mtime > built_at:
                    return True
            except OSError:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def fragment_for_prompt(workspace: str) -> str:
    """Synchronous convenience twin: renders from the loaded cache with
    the cheap optimistic probe only. The event-loop caller should use
    ``fragment_for_prompt_async`` — it runs the full off-loop freshness
    check and refreshes the cache. Empty string on any failure —
    optional context must never break a turn."""
    if not fragment_enabled():
        return ""
    try:
        from backend.agent import tools as tools_mod

        root = tools_mod.workspace_root(workspace)
        from backend.agent import remote as remote_mod

        # #1428 review: the same target decision as the file tools — an
        # unnamespaced workspace with an active legacy connection executes
        # remotely, so the client cache must not ride the remote prompt.
        if remote_mod.get_remote() is not None:
            return ""
        cache = _load_cache(cache_path(str(root)))
        if cache is None:
            # Cold prompt build: no blocking build — the fragment simply
            # stays absent THIS turn — but a shared, non-blocking
            # build is scheduled so later turns (and the tool) serve it.
            _schedule_warm(root)
            return ""
        if _cache_stale(root, cache):
            # #1428 review: an existing cache loaded without a freshness
            # check never refreshed for fragment-only usage either.
            _schedule_warm(root)
        return _render_fragment(cache)
    except Exception:  # noqa: BLE001
        return ""


async def fragment_for_prompt_async(workspace: str) -> str:
    """Event-loop twin of ``fragment_for_prompt`` with the FULL freshness
    check off the loop (#1428 review): the synchronous probe stays only a
    cheap first pass — the authoritative staleness decision
    (_needs_rebuild: HEAD sha, EVERY indexed file's mtime, the new-file
    walk) runs in the thread pool, and a stale cache is refreshed by the
    shared in-flight rebuild before the fragment renders. Never raises:
    optional context must never break a turn."""
    if not fragment_enabled():
        return ""
    try:
        from backend.agent import tools as tools_mod
        from backend.agent import remote as remote_mod

        root = tools_mod.workspace_root(workspace)
        if remote_mod.get_remote() is not None:
            return ""
        cache = _load_cache(cache_path(str(root)))
        stale = await asyncio.to_thread(_needs_rebuild, root, cache)
        if stale:
            # Cold cache or stale: schedule/await the shared, non-blocking
            # rebuild. Cold stays absent THIS turn (the build is shared, so
            # later turns and the tool serve it); a stale cache serves its
            # loaded bytes while the rebuild refreshes for next time.
            _schedule_warm(root)
            if cache is None:
                return ""
        return _render_fragment(cache)
    except Exception:  # noqa: BLE001 — optional context never breaks a turn
        return ""


def _render_fragment(cache: dict) -> str:
    """Render the prompt fragment from a loaded cache dict. Pure and
    synchronous — the staleness decision belongs to the callers."""
    try:
        files = cache.get("files", [])
        if not files:
            return ""
        # Byte-stable freshness marker (no age seconds: the fragment rides
        # the per-turn append and a churning age line would defeat the
        # prefix cache; the tool result carries the precise age).
        lines = [
            "# Workspace map",
            f"({len(files)} files, {cache.get('total_symbols', 0)} symbols"
            "; use the workspace_map tool for ranked detail)",
        ]
        # Top-level layout: distinct top-level dirs (bounded).
        tops = sorted({f["path"].split("/")[0] for f in files})
        if tops:
            lines.append("Top-level: " + ", ".join(tops[:16]))
        budget = FRAGMENT_TOKEN_CAP
        used = sum(len(l) for l in lines) // _CHARS_PER_TOKEN
        for f in files[:20]:  # rank order
            names = [s["name"] for s in f["symbols"][:6]]
            if not names:
                continue
            line = f"- {f['path']}: " + ", ".join(names)
            cost = len(line) // _CHARS_PER_TOKEN
            if used + cost > budget:
                break
            used += cost
            lines.append(line)
        text = "\n".join(lines)
        # #1428 review: the cap binds the FINAL text's UTF-8 BYTES, marker
        # included - the schema and the test pin the byte cap, and a
        # character slice could still serialize over it (the ellipsis alone
        # is 3 bytes; non-ASCII names inflate further).
        cap_bytes = FRAGMENT_TOKEN_CAP * _CHARS_PER_TOKEN
        if len(text.encode("utf-8")) > cap_bytes:
            while len(text.encode("utf-8")) > cap_bytes - len("…".encode("utf-8")):
                text = text[:-1]
            text += "…"
        return text
    except Exception:  # noqa: BLE001
        return ""


def fragment_enabled() -> bool:
    """config: workspace_map.fragment_enabled — default OFF (Q1 ruling:
    off until measured through the ledger/manifest)."""
    try:
        from backend.agent.config import load_config

        section = load_config().get(FRAGMENT_CONFIG_KEY) or {}
        return section.get(FRAGMENT_ENABLED_KEY) is True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# schema + executor
# ---------------------------------------------------------------------------

WORKSPACE_MAP_SCHEMA = {
    "type": "function",
    "function": {
        "name": WORKSPACE_MAP_TOOL,
        "description": (
            "Query the workspace's symbol map: ranked definitions with "
            "signatures for a name pattern, cross-file reference counts, "
            "and dirty flags on files with uncommitted edits. Use this "
            "instead of re-reading whole files to find where things are "
            "defined. Deterministic static analysis - no semantic search."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": (
                        "Name pattern to match (symbol or file name, e.g. "
                        "'scheduler', 'RateLimit', 'git*'). Empty = the whole "
                        "workspace."
                    ),
                },
                "budget": {
                    "type": "integer",
                    "description": (
                        "Token budget for the result (default 1500). "
                        "Results are added in rank order until the budget "
                        "fills."
                    ),
                },
            },
        },
    },
}


async def workspace_map(
    workspace: str,
    pattern: str = "",
    budget: int = DEFAULT_TOKEN_BUDGET,
) -> dict:
    """The tool executor. Never raises (execute_tool's contract)."""
    from backend.agent import tools as tools_mod

    try:
        budget = max(200, min(int(budget or DEFAULT_TOKEN_BUDGET), 20000))
        map_, _rebuilt = await get_map(workspace)
        if map_.get("remote"):
            return {
                "info": (
                    "remote workspaces are not mapped in this version; "
                    "read files on the owning host directly"
                )
            }
        if map_.get("empty"):
            # Cold + failed: serve the coarse fallback honestly.
            root = tools_mod.workspace_root(workspace)
            listing = sorted(
                p.name for p in root.iterdir() if not p.name.startswith(".")
            )[:40] if root.exists() else []
            return {
                "info": (
                    "no symbol data; file list follows"
                ),
                "files": listing,
            }
        root = tools_mod.workspace_root(workspace)
        # #1428 review: the git status subprocess and the renderer's
        # file reads run OFF the event loop - a read-classified tool must
        # not delay unrelated work on the serving loop.
        dirty = await asyncio.to_thread(_dirty_files, root)
        return await asyncio.to_thread(
            render_tool_result, map_, pattern, budget, dirty)
    except Exception as e:  # noqa: BLE001 — the tool never raises
        return {"error": f"{type(e).__name__}: {e}"}