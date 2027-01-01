"""Persistent per-project memory: markdown files under ~/.yaah/memory/.
Agents must consult this memory before acting on any task.
Agents must consult this memory before acting on any task.
Agents must consult this memory before acting on any task.

ZCode-style: one fact per file (a slug like ``user-prefers-dark-ui.md``
with frontmatter: ``name``, ``description``, ``metadata.type``) plus a
``MEMORY.md`` index whose one-line entries are injected into the system
prompt every turn. The model decides what is worth remembering — by
charter (ADR-0009), memory models the OWNER: user facts and working
feedback only, never workflow/project state (the tracker and repo own
those; see _WHEN_TO_SAVE) — and maintains both the files and the index
itself via the memory_save / memory_read / memory_search / memory_delete tools.

Memory is scoped per workspace — a stable hash of the workspace path
(remote-namespaced workspaces hash their raw ``remote:<host>:<path>``
string, so a remote project's memories stay client-local). The tools
take a slug, never a path: this module resolves
``<memory_root>/<project>/<slug>.md`` itself, so nothing here can touch
files outside the memory root and the sandbox rules are untouched.
"""
import hashlib
import os
import re
from pathlib import Path

# YAAH_MEMORY_PATH lets the test suite redirect this (default is the
# user's real ~/.yaah/memory).
def memory_root() -> Path:
    return Path(
        os.environ.get("YAAH_MEMORY_PATH") or Path.home() / ".yaah" / "memory"
    )


MAX_MEMORY_BODY_CHARS = 20_000
# The index block the model sees each turn. Raised 12K -> 25K so the whole
# store renders instead of hiding entries behind a memory_search call - a
# dropped entry is only discoverable by search, and recall is what the model
# keeps forgetting to do. Kept under the model's context budget.
MAX_INDEX_CHARS = 25_000
# Manifest cap: the model sees at most this many index lines. A store past
# this truncates to the newest 200 (same bound as the extraction writer's
# manifest), newest-first.
MANIFEST_FILE_LIMIT = 200
MAX_SLUG_LEN = 80

# The heading of the full-index memory block. #1383: the shelf reuses it
# verbatim so slotcache's cut marker and both render shapes stay in sync.
MEMORY_HEADING = (
    "# Persistent memory (yours — for THIS project)\n\n"
    "The full list of this project's saved memories, reloaded every turn "
    "and across every conversation. This is authoritative context: read "
    "it before you start a task, and consult it on every turn. A fact you "
    "saved is knowledge you no longer have to re-derive — check it before "
    "assuming you don't already know the answer.\n\n"
)


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,%d}$" % (MAX_SLUG_LEN - 1))

MEMORY_TEMPLATE = """# Persistent memory

One line per memory file below; the files hold the detail.
"""


def _case_insensitive_fs() -> bool:
    # Module-level so tests can flip it — patching os.name globally breaks
    # pathlib on the CI runner (Path() would try to build a WindowsPath).
    return os.name == "nt"


def project_key(workspace: str | None) -> str:
    """Stable 16-hex key for a workspace. Remote-namespaced workspaces
    (`remote:<host_id>:<path>`) hash the raw namespaced string — those
    paths name files on the host and must never collide with a local
    directory of the same spelling. Everything else hashes the resolved
    workspace root (lower-cased on case-insensitive filesystems so
    `C:\\Proj` and `c:\\proj` share one memory)."""
    from backend.agent.tools import workspace_root

    ws = (workspace or "").strip()
    if ws.startswith("remote:"):
        key_input = ws
    else:
        p = workspace_root(ws)
        key_input = p.as_posix()
        if _case_insensitive_fs():
            key_input = key_input.lower()
    return hashlib.sha1(key_input.encode("utf-8")).hexdigest()[:16]


def memory_dir(workspace: str | None) -> Path:
    return memory_root() / project_key(workspace)


def _slug(name: str) -> str | None:
    slug = (name or "").strip().lower().replace("_", "-")
    slug = re.sub(r"\s+", "-", slug)
    if not _SLUG_RE.match(slug):
        return None
    return slug


def _index_path(workspace: str | None) -> Path:
    return memory_dir(workspace) / "MEMORY.md"


def ensure_dir(workspace: str | None) -> Path:
    """Create the project's memory dir and seed MEMORY.md when missing.
    Never overwrites an existing index. Best-effort; returns the dir."""
    d = memory_dir(workspace)
    if not d.is_dir():
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # callers surface the write error; never crash here
    idx = d / "MEMORY.md"
    if not idx.exists():
        try:
            idx.write_text(MEMORY_TEMPLATE, encoding="utf-8")
        except OSError:
            pass
    return d


def _frontmatter_escape(value: str) -> str:
    import json

    return json.dumps(str(value), ensure_ascii=False)


def index_entry_line(title: str, slug: str, description: str) -> str:
    desc = " ".join(str(description).split())[:200]
    return f"- [{(title or slug).strip()}]({slug}.md) — {desc}"


def _update_index(workspace: str | None, slug: str, entry: str | None) -> None:
    """Rewrite MEMORY.md with `entry` replacing any existing line for
    `slug` (entry=None removes the line). Missing index is recreated."""
    idx = _index_path(workspace)
    lines: list[str] = []
    if idx.exists():
        try:
            lines = idx.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
    marker = f"]({slug}.md)"
    lines = [ln for ln in lines if marker not in ln]
    if entry is not None:
        lines.append(entry)
    try:
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    except OSError:
        pass  # the memory file itself is saved; index is best-effort


def save_memory(
    workspace: str | None,
    name: str,
    title: str,
    description: str,
    mtype: str,
    content: str,
) -> dict:
    """Write one memory file (frontmatter + body) and update the index.

    The body is capped explicitly so the +2048 frontmatter/title slack can
    never eat the tail of the fact; a truncated save says so in the result
    (``truncated: true``) instead of reporting a clean save (#192)."""
    slug = _slug(name)
    if slug is None:
        return {
            "error": f"Invalid memory name: {name!r}. Use kebab-case "
            f"(letters, digits, hyphens; max {MAX_SLUG_LEN} chars)."
        }
    if not (content or "").strip():
        return {"error": "content is required (the fact itself)."}
    mtype = str(mtype or "project").strip().lower()
    if mtype not in ("user", "feedback", "project", "reference"):
        mtype = "project"
    d = ensure_dir(workspace)
    path = d / f"{slug}.md"
    body = content.strip()
    truncated = len(body) > MAX_MEMORY_BODY_CHARS
    if truncated:
        body = body[:MAX_MEMORY_BODY_CHARS] + "\n…[truncated]"
    text = (
        "---\n"
        f"name: {slug}\n"
        f"description: {_frontmatter_escape(description or title or slug)}\n"
        "metadata:\n"
        f"  type: {mtype}\n"
        "---\n\n"
        f"# {title or slug}\n\n"
        f"{body}\n"
    )
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as e:
        return {"error": f"Could not write memory: {e}"}
    _update_index(workspace, slug, index_entry_line(title, slug, description))
    result = {"saved": slug, "path": str(path), "type": mtype}
    if truncated:
        result["truncated"] = True
    return result


def read_memory(workspace: str | None, name: str) -> dict:
    slug = _slug(name)
    if slug is None:
        return {"error": f"Invalid memory name: {name!r}"}
    path = memory_dir(workspace) / f"{slug}.md"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"error": f"No memory named {slug}"}
    return {"name": slug, "path": str(path), "content": text[:MAX_MEMORY_BODY_CHARS]}


def search_memory(workspace: str | None, query: str) -> dict:
    """List memories matching `query` across the project's whole store
    (#367): the prompt index drops entries when it exceeds
    MAX_INDEX_CHARS, and a dropped slug is otherwise undiscoverable —
    memory_read needs the name and nothing else enumerates the store.
    Simple case-insensitive substring match over each file's frontmatter
    description, title and body; ponytail: linear scan, a real retrieval
    index only if the store ever grows past a few hundred files."""
    q = (query or "").strip().lower()
    if not q:
        return {"error": "query is required."}
    d = memory_dir(workspace)
    try:
        paths = sorted(p for p in d.glob("*.md") if p.name != "MEMORY.md")
    except OSError:
        paths = []
    matches = []
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hay = text.lower()
        if q not in hay:
            continue
        fm = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
        desc = ""
        if fm:
            dm = re.search(r'^description:\s*"?(.*?)"?\s*$', fm.group(1), re.M)
            if dm:
                desc = dm.group(1).strip()
        i = hay.find(q)
        snippet = " ".join(text[max(0, i - 60):i + 100].split())
        matches.append({"name": p.stem, "description": desc, "snippet": snippet})
    return {"query": q, "count": len(matches), "matches": matches}


def delete_memory(workspace: str | None, name: str) -> dict:
    slug = _slug(name)
    if slug is None:
        return {"error": f"Invalid memory name: {name!r}"}
    path = memory_dir(workspace) / f"{slug}.md"
    try:
        path.unlink()
    except FileNotFoundError:
        return {"error": f"No memory named {slug}"}
    except OSError as e:
        return {"error": f"Could not delete memory: {e}"}
    _update_index(workspace, slug, None)
    return {"deleted": slug}


# ------------------------------------------------------------ prompt side

_CONSULT_MEMORY = """\
## Consult memory before acting
Before acting on any task, check your persistent memory for relevant facts, rules, and past experiences. Use memory_search to find entries matching the task. Memory contains project-specific rules, user preferences, past mistakes, and workflow lessons that should inform your approach. Do not skip this step — memory is how the agent avoids repeating past mistakes.
"""

_WHEN_TO_SAVE = """\
## When to save a memory
Memory is a model of the owner, not a log of actions. Before saving, \
apply the retention test: would a fresh session, handed only the repo \
and the tracker, work differently for this user without it? If no, \
do not save it.

Save proactively (don't wait to be asked) when the test passes:
- user: who the user is — role, expertise, environment quirks, stated \
preferences.
- feedback: guidance they give on how you should work — corrections and \
confirmed approaches. Include **Why:** and **How to apply:** lines.
- reference (rare): a durable pointer to an external resource the owner \
returns to (URL, dashboard, ticket queue).

Never save — these have exactly one home, and memory is not it:
- workflow state (issue filed, PR opened, review round, CI status, \
merge, release): the issue tracker owns this.
- project knowledge (architecture, bugs, fixes, plans, constraints): \
the repo owns this (GLOSSARY.md, docs/, ADRs).
- anything the repo or tracker already records, or details that only \
matter to the current conversation.

Hygiene: reuse/update an existing memory instead of creating a \
near-duplicate; delete memories that turn out to be wrong. Keep index \
entries to one line (under ~200 chars); the detail goes in the memory \
file.
"""


_ENTRY_RE = re.compile(r"\]\(([^)]+\.md)\)")

_PINNED_TYPES = ("user", "feedback")


def _entry_type(idx_dir: Path, line: str, _cache: dict | None = None) -> str:
    """The memory file's metadata.type for an index line ('project' when
    the file is missing or unreadable — unpinned by default).

    `_cache` maps memory-file path -> type so one index render reads each
    linked file at most once (CodeRabbit return trip #1 on PR #251: the
    naive version re-read per line, O(n) disk reads over n lines)."""
    m = _ENTRY_RE.search(line)
    if not m:
        return "project"
    f = idx_dir / m.group(1)
    if _cache is not None and str(f) in _cache:
        return _cache[str(f)]

    def _finish(t: str) -> str:
        if _cache is not None:
            _cache[str(f)] = t
        return t

    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _finish("project")
    fm = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not fm:
        return _finish("project")
    # pyyaml reads the frontmatter; only metadata.type classifies the
    # entry. (Bare top-level `type:` keys do NOT shadow it — the line
    # parser here once did, CodeRabbit return trip #1 on PR #251.)
    try:
        import yaml

        meta = yaml.safe_load(fm.group(1)) or {}
    except Exception:
        return _finish("project")
    # metadata must be a mapping for the .get() below; `metadata: 123` or
    # `metadata: [user]` would otherwise raise AttributeError OUTSIDE the
    # partition's try (the prefix render calls _entry_type again), which
    # would make index_for_prompt raise and drop the whole memory block.
    md = meta.get("metadata") if isinstance(meta, dict) else None
    t = md.get("type") if isinstance(md, dict) else None
    # Non-string type values (e.g. `type: 123`) would make .strip() raise;
    # the caller (index_for_prompt) is documented as never raising, and the
    # partition's broad except would silently unpin every user/feedback
    # entry over one such file — so coerce to 'project' like a missing type.
    t = (t or "project").strip().lower() if isinstance(t, str) else "project"
    return _finish(
        t if t in ("user", "feedback", "project", "reference") else "project"
    )


def _entry_type_line(idx_dir: Path, line: str, _cache: dict | None) -> str:
    """The manifest line for `line`: its type tag plus the original link.
    Type-prefixed so the model sees `[user]`/`[feedback]`/`[project]`/
    `[reference]` at a glance (YCode's manifest style) — recall is what the
    model keeps forgetting, and a visible type cuts the search it avoids."""
    t = _entry_type(idx_dir, line, _cache)
    return f"[{t}] {line}"


def index_for_prompt(workspace: str | None) -> str:
    """The persistent-memory block for the system prompt: the project's
    MEMORY.md index, rendered as a manifest, plus save/read/delete usage.
    Empty string while the project has no index yet beyond the template — a
    fresh project gets no prompt noise until a first memory exists. Never
    raises.

    Manifest render (YCode recall parity): every line is type-prefixed
    (`[user]`, `[feedback]`, `[project]`, `[reference]`) and newest-first,
    capped at MANIFEST_FILE_LIMIT entries, so the whole store lives in the
    model's context each turn instead of being hidden behind a memory_search
    the model forgets to call. Over MAX_INDEX_CHARS the oldest entries drop
    first; user/feedback pin to the top so they survive trimming. MEMORY.md
    is append-only (oldest first), so newest-first is the reversed list."""
    idx = _index_path(workspace)
    try:
        text = idx.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001 — optional context must never break a turn
        return ""
    if not text or text == MEMORY_TEMPLATE.strip():
        return ""
    # The template's own leading heading is stripped so the block renders
    # its heading exactly once, even after a user edit reintroduces it.
    text = re.sub(r"^#\s+Persistent memory[^\n]*\n*", "", text).strip()
    # Only real entries (a "(slug.md)" link) render; the template's own
    # "One line per memory file below" description line is not an entry and
    # must not surface as a bogus [project] row.
    lines = [ln for ln in text.splitlines() if ln.strip() and _ENTRY_RE.search(ln)]
    try:
        types: dict = {}
        pinned_idxs = {
            i
            for i, ln in enumerate(lines)
            if _entry_type(idx.parent, ln, types) in _PINNED_TYPES
        }
        # Partition by position, not content membership: an unpinned line
        # byte-identical to a pinned line must still render (CodeRabbit
        # return trip #1 on PR #251). Both lists stay oldest-first; MEMORY.md
        # is append-only, so newest-first is the reversed list at render.
        pinned = [ln for i, ln in enumerate(lines) if i in pinned_idxs]
        rest = [ln for i, ln in enumerate(lines) if i not in pinned_idxs]
    except Exception:  # noqa: BLE001 — optional context must never break a turn
        pinned, rest = [], lines

    # Trim oldest-first, keeping the newest. Two independent guards: an
    # entry-count cap (MANIFEST_FILE_LIMIT) and a char cap (MAX_INDEX_CHARS).
    # The char guard is computed below against the rendered block; the entry
    # guard here bounds how much we render at all. Pinned types survive.
    # Either guard that drops an entry sets `dropped` — the truncation marker
    # must announce that the index is partial, even when the surviving body
    # then fits the char budget and the char trim never runs.
    dropped = len(pinned) + len(rest) > MANIFEST_FILE_LIMIT
    while len(pinned) + len(rest) > MANIFEST_FILE_LIMIT:
        if rest:
            rest.pop(0)
        elif pinned:
            pinned.pop(0)
        else:
            break

    # Render newest-first: reverse each append-ordered list, pinned on top.
    # Type-prefix each line (manifest style) so the model sees the type at a
    # glance. `_entry_type` reads each linked file at most once via `_cache`.
    pinned = list(reversed(pinned))
    rest = list(reversed(rest))
    ordered = pinned + rest
    prefixed = [_entry_type_line(idx.parent, ln, types) for ln in ordered]
    body = "\n".join(prefixed)

    # The heading and footer below are the EXACT strings the final `return`
    # renders — defining them once keeps the budget's measurement identical to
    # the block it decides to trim. A divergent copy lets the returned block
    # exceed MAX_INDEX_CHARS by the divergence: PR #818's original logic
    # compared only `len(body)`, and the wrapper copy here had drifted from
    # the return text (longer intro, different footer spacing) so a body right
    # at the budget still overshot the cap by ~70 chars.
    heading = (
        MEMORY_HEADING +
        "Each line links a file you can read with the memory_read tool.\n\n"
    )
    footer = (
        "\n\nMaintain this memory with the memory_save, memory_read, "
        "memory_delete tools.\n\n"
        f"{_WHEN_TO_SAVE}\n\n{_CONSULT_MEMORY}"
    )
    marker = (
        "\n…[truncated] — older entries were trimmed from this "
        "index but still exist on disk; use memory_search to find "
        "them by topic, then memory_read the slug."
    )
    # The final block is exactly heading + body + footer (plus the marker when
    # trimmed), so reserve all three in the body's budget.
    budget = MAX_INDEX_CHARS - len(heading) - len(footer) - len(marker)
    # `rest` and `pinned` are newest-first here, so pop from the END to drop
    # the oldest. Rebuild the rendered body each pass; no re-reversing.
    # Trim when EITHER limit removed entries: the char budget may already be
    # satisfied after the count cap, but the marker must still announce that
    # the index is partial.
    if dropped or len(body) > budget:
        while rest and len(body) > budget:
            rest.pop()
            ordered = pinned + rest
            prefixed = [_entry_type_line(idx.parent, ln, types) for ln in ordered]
            body = "\n".join(prefixed)
        if len(body) > budget:
            while pinned and len(body) > budget:
                pinned.pop()
                ordered = pinned + rest
                prefixed = [_entry_type_line(idx.parent, ln, types) for ln in ordered]
                body = "\n".join(prefixed)
        body = body + marker
    return heading + body + footer
