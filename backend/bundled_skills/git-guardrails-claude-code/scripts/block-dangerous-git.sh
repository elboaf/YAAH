#!/bin/bash
# Project-scoped guard against dangerous git commands.
#
# Claude Code feeds the tool call's JSON on stdin; we parse
# tool_input.command and block destructive git operations before they run.
#
# The guard matches the git subcommand at its executable position (skipping
# global options) rather than as a substring of the whole command, so a
# read-only command that merely contains the text "git push" (e.g.
# grep -n 'git push' README.md is allowed, while git push and
# git -C . push are both blocked.

INPUT=$(cat)

if command -v python3 >/dev/null 2>&1; then
  python3 -c '
import json, shlex, sys

raw = sys.stdin.read()
try:
    data = json.loads(raw)
    command = data.get("tool_input", {}).get("command", "")
except Exception:
    command = ""

if not command:
    sys.exit(0)

# Two-character and single-character shell separators. Order matters: the
# two-character operators are matched before the single-character ones so the
# index advances past the whole operator.
_TWO_SEP = ("&&", "||")
_ONE_SEP = (";", "\n", "|")

def _split_commands(cmd):
    """Split on top-level shell operators, respecting single/double quotes."""
    out, cur = [], []
    in_s = in_d = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\x27" and not in_d:   # single quote
            in_s = not in_s; cur.append(ch); i += 1; continue
        if ch == "\"" and not in_s:    # double quote
            in_d = not in_d; cur.append(ch); i += 1; continue
        if not in_s and not in_d:
            two = cmd[i:i+2]
            if two in _TWO_SEP:
                out.append("".join(cur)); cur = []; i += 2; continue
            if ch in _ONE_SEP:
                out.append("".join(cur)); cur = []; i += 1; continue
        cur.append(ch); i += 1
    if "".join(cur).strip():
        out.append("".join(cur))
    return out

def _looks_like_subcmd(t):
    """True if token t reads as a git subcommand, not an option or value.

    Git subcommands are lowercase words (push, status, log). Options start
    with a dash; arguments are paths or values (key=val, a path). A token is
    subcommand-like when it starts with a lowercase letter and has no dash
    or equals sign. This lets --no-pager push resolve to push (push is a
    subcommand) while --git-dir /tmp resolves to /tmp as the option value.
    """
    return len(t) >= 2 and t[0].islower() and "-" not in t and "=" not in t


def _git_sub(tokens):
    """Return the git subcommand after skipping global options, or None.

    tokens[0] must be the git executable. Global options are skipped:
    -C <dir> (takes an argument), --opt=value (no separate arg),
    --opt <value> (separate arg), and other short/long options. A valueless
    boolean flag (e.g. --no-pager, --force) is skipped only when its next
    token is not itself the subcommand, so --no-pager push still resolves to
    push.
    """
    if not tokens:
        return None
    # Leading environment assignments (e.g. GIT_TERMINAL_PROMPT=0 git push)
    # are stripped so the guard reads the inner git subcommand instead of
    # treating the assignment as the executable. This must run before the
    # wrapper resolution below, otherwise env git push would strip the
    # assignment, leave git push intact, and still resolve correctly.
    while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
        tokens = tokens[1:]
    if not tokens:
        return None
    # The git executable is not always spelled git or git.exe. It may be
    # path-prefixed (/usr/bin/git, C:\\...\\git.exe, ./git) or run through a
    # shell wrapper (command git, env git, sudo git, time git, nice git,
    # nohup git, setsid git). Strip a leading path and fall back to the
    # basename, then accept the wrapper keywords so the guard reads the real
    # git subcommand instead of treating the wrapper as the executable and
    # letting the push slip past.
    # Strip leading subshell punctuation (open paren, close paren, dollar,
    # bang, double quote, single quote, backtick) from the executable so that
    # "(git push" resolves to the inner git subcommand instead of slipping
    # past on a "(git" executable. chr(39) and chr(96) are the single quote
    # and backtick, written with chr() so they do not break the bash
    # single-quoted python3 -c wrapper.
    exe = tokens[0].lstrip("($!\"" + chr(39) + chr(96))
    if exe in ("command", "env", "sudo", "time", "nice", "nohup", "setsid",
               "xargs", "stdbuf"):
        tokens = tokens[1:]
        if not tokens:
            return None
        exe = tokens[0]
    exe = exe.replace("\\", "/").split("/")[-1]
    if exe not in ("git", "git.exe"):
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
            # -c key=value (or -c value) takes a single argument. Skip the
            # flag and its argument so the guard reads the real subcommand
            # instead of returning the config value (core.pager=cat) as if it
            # were the subcommand, which would let git -c ... push slip past.
            i += 2
            continue
        if t.startswith("-") and len(t) > 1:
            i += 1
            continue
        return t
    return None

def _block(cmd):
    """True if this command is a dangerous git operation."""
    # Normalize Windows backslash paths before tokenizing. shlex.split does
    # not treat backslash as a path separator on Windows and mangles tokens
    # like C:\Git\bin\git.exe push (the \G becomes an invalid escape that
    # shlex strips). Forward slashes are a valid path separator on Windows, so
    # this only rewrites the path prefix and does not change any subcommand.
    cmd = cmd.replace("\\", "/")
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
' <<<"$INPUT"
else
  # Fallback: no python3. Parse with a simple sed and substring-match the
  # first token after git. This is less precise than the python path but
  # still blocks the common git push case.
  COMMAND=$(echo "$INPUT" | sed -n 's/.*"command"[[:space:]]*:[[:space:]]*"\(.*\)".*/\1/p')
  case "$COMMAND" in
    *git\ push*|*git\ reset\ --hard*|*git\ clean\ -f*|*git\ branch\ -D*|*git\ checkout\ .*|*git\ restore\ .*)
      echo "BLOCKED: '$COMMAND' matches a dangerous git pattern." >&2
      exit 2
      ;;
  esac
  exit 0
fi
