#!/bin/bash
# Project-scoped guard against dangerous git commands.
#
# Claude Code feeds the tool call's JSON on stdin; we parse
# tool_input.command and block destructive git operations before they run.
#
# The guard matches the git subcommand at its executable position (skipping
# global options) rather than as a substring of the whole command, so a
# read-only command that merely contains the text "git push" (e.g.
# `grep -n 'git push' README.md`) is allowed, while `git push` and
# `git -C . push` are both blocked.

INPUT=$(cat)

if command -v python3 >/dev/null 2>&1; then
  python3 - "$INPUT" <<'PYEOF'
import json, shlex, sys

raw = sys.argv[1]
try:
    data = json.loads(raw)
    command = data.get("tool_input", {}).get("command", "")
except Exception:
    command = ""

if not command:
    sys.exit(0)

# Independent commands are separated by these shell operators.
_SEPS = ("&&", "||", ";", "|")

def _split_commands(cmd):
    """Split on top-level shell operators, respecting single/double quotes."""
    out, cur = [], []
    in_s = in_d = False
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if ch == "\x27" and not in_d:   # single quote
            in_s = not in_s; cur.append(ch); i += 1; continue
        if ch == "\"" and not in_s:    # double quote
            in_d = not in_d; cur.append(ch); i += 1; continue
        if not in_s and not in_d:
            # Match the two-character operators before the single-character
            # ones so the index advances past the whole operator. Matching a
            # two-char operator with a single `i += 1` leaves one `&`/`|`
            # glued to the next segment; shlex then fails to split it and the
            # segment is skipped, so `git status && git push` (push is the
            # second segment) slips past the guard. `|` is also a separator:
            # `git status | git push` must split so the trailing push is seen.
            if cmd[i:i+2] in ("&&", "||"):
                out.append("".join(cur)); cur = []; i += 2; continue
            if ch in ";\n|":
                out.append("".join(cur)); cur = []; i += 1; continue
        cur.append(ch); i += 1
    if "".join(cur).strip():
        out.append("".join(cur))
    return out

def _looks_like_subcmd(t):
    """True if token reads as a git subcommand, not an option or argument.

    Git subcommands are lowercase words (`push`, `status`, `log`). Options
    start with `-`; arguments are paths or values (`/tmp`, `key=val`). A
    token is subcommand-like when it starts with a lowercase letter and has
    no dash or `=`.
    """
    return len(t) >= 2 and t[0].islower() and "-" not in t and "=" not in t


def _git_sub(tokens):
    """Return the git subcommand after skipping global options, or None.

    tokens[0] must be the git executable. Global options are skipped:
    -C <dir> (takes an argument), --opt=value (inline value), --opt <value>
    (argument unless the value is itself the subcommand), and other
    short/long options.

    A long option without `=` either takes a separate argument or is a
    boolean flag (e.g. `--no-pager`, `--force`) — the guard cannot tell
    which without a hardcoded list. Instead, look at the next token: if it
    reads as a subcommand, it is the subcommand (so `--no-pager push`
    resolves to push); otherwise it is the option's argument.

    Leading subshell punctuation and a trailing ) are stripped from each
    token so a subshell reads as its inner command: "(git push", "$(git
    push", and "( git push )" all resolve to the "push" subcommand instead
    of slipping past the guard on a "(git" executable.
    """
    tokens = [t.strip("($!\"") for t in tokens]
    tokens = [t for t in tokens if t]
    # Leading environment assignments (e.g. `GIT_TERMINAL_PROMPT=0 git push`)
    # are stripped so the guard reads the inner git subcommand instead of
    # treating the assignment as the executable and letting the push slip past.
    while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
        tokens = tokens[1:]
    if not tokens or tokens[0] not in ("git", "git.exe"):
        return None
    i, n = 1, len(tokens)
    while i < n:
        t = tokens[i]
        if t == "--":
            return tokens[i + 1] if i + 1 < n else None
        if t.startswith("--"):
            # `--opt=value` carries its value inline. `--opt value` takes a
            # separate argument, unless that value is itself the subcommand
            # (e.g. `--no-pager push` reads as push, not `--no-pager` eating
            # it). This closes the `--no-pager/--verbose/--force/--dry-run`
            # bypass where a boolean flag swallowed the push subcommand.
            if "=" in t or (i + 1 < n and _looks_like_subcmd(tokens[i + 1])):
                i += 1
            else:
                i += 2
            continue
        if t == "-C":
            i += 2
            continue
        if t == "-c":
            # -c takes a single argument (e.g. -c core.pager=cat). Skipping
            # only -c would return that argument as the subcommand and let a
            # `git -c ... push` slip past the guard.
            i += 2
            continue
        if t.startswith("-") and len(t) > 1:
            i += 1
            continue
        return t
    return None

def _block(cmd):
    """True if this command is a dangerous git operation."""
    for seg in _split_commands(cmd):
        try:
            tokens = shlex.split(seg)
        except ValueError:
            continue
        if not tokens:
            continue
        sub = _git_sub(tokens)
        if not sub:
            continue
        if sub == "push":
            return True
        if sub == "reset" and "--hard" in tokens:
            return True
        if sub == "clean" and any(t.startswith("-f") for t in tokens):
            return True
        if sub == "branch" and "-D" in tokens:
            return True
        if sub in ("checkout", "restore") and "." in tokens:
            return True
    return False

try:
    if _block(command):
        print("BLOCKED: %r matches a dangerous git pattern." % command, file=sys.stderr)
        sys.exit(2)
except Exception as e:
    # A guard that cannot parse the command must not crash Claude Code; let it
    # through rather than failing the whole tool call.
    sys.exit(0)
sys.exit(0)
PYEOF
else
  # Fallback: no python3. Parse with a simple sed and substring-match the
  # first token after 'git'. This is less precise than the python path but
  # still blocks the common `git push` case.
  COMMAND=$(echo "$INPUT" | sed -n 's/.*"command"[[:space:]]*:[[:space:]]*"\(.*\)".*/\1/p')
  case "$COMMAND" in
    *git\ push*|*git\ reset\ --hard*|*git\ clean\ -f*|*git\ branch\ -D*|*git\ checkout\ .*|*git\ restore\ .*)
      echo "BLOCKED: '$COMMAND' matches a dangerous git pattern." >&2
      exit 2
      ;;
  esac
  exit 0
fi
