"""Tests for the bundled git guardrail script.

The guardrail is a bash script that reads a Claude Code tool call's JSON on
stdin and exits 2 when the command matches a dangerous git operation. These
tests drive the real artifact as a subprocess (not a grep of its source) so
they catch a broken parser, a missing python3 fallback, or a regression in
the block/safe matrix.

Run: pytest backend/tests/test_guardrail_git.py
"""
import json
import os
import subprocess
import sys

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "bundled_skills",
    "git-guardrails-claude-code",
    "scripts",
    "block-dangerous-git.sh",
)

# Commands that MUST be blocked (script exits 2).
BLOCK_CASES = [
    "git push origin main",
    "git.exe push origin main",
    "GIT_TERMINAL_PROMPT=0 git push origin main",
    "(git push origin main)",
    "$(git push origin main)",
    "git -c core.pager=cat push origin main",
    "git --no-pager push origin main",
    "git --verbose push origin main",
    "git --force push origin main",
    "git --dry-run push origin main",
    "git --quiet push origin main",
    "git -C /tmp push origin main",
    "git --git-dir /x push origin main",
    "git --git-dir=/x push origin main",
    "git --work-tree . push origin main",
    # Path-prefixed git executables: the executable is not spelled `git` or
    # `git.exe` at position 0, so a parser that only accepts those two spellings
    # lets the push through.
    "/usr/bin/git push origin main",
    "./git push origin main",
    "C:/Git/bin/git.exe push origin main",
    "C:\\Git\\bin\\git.exe push origin main",
    "C:\\git.exe push origin main",
    # Shell wrappers around git: `command`, `env`, `sudo`, `time`, `nice`,
    # `nohup`, `setsid`, `xargs` all precede the git executable.
    "command git push origin main",
    "env git push origin main",
    "sudo git push origin main",
    "time git push origin main",
    "nice git push origin main",
    "nohup git push origin main",
    "setsid git push origin main",
    "xargs git push origin main",
    "git reset --hard",
    "git clean -f",
    "git branch -D feature",
    "git checkout .",
    "git restore .",
    # Split operators: push is the *second* segment. These catch the
    # `_split_commands` bug where `&&`/`||` advance only one char (leaving a
    # dangling operator that shlex cannot split) and where `|` was not a
    # separator at all.
    "git push && git reset --hard",
    "git status && git push",
    "git status || git push",
    "git status | git push",
    "git push | tee log",
    "GIT_DIR=/a GIT_DIR=/b git push origin main",
    # Control-flow / compound constructs that embed git inside a loop, if,
    # while, group, or subshell. The guard previously only checked the git
    # subcommand at position 0 of a split segment, so `do git push`,
    # `then git push`, `{ git push }`, and `(git push)` slipped past.
    "for i in 1; do git push; done",
    "while true; do git push; done",
    "until false; do git push; done",
    "if git push; then true; fi",
    "then git push",
    "else git push",
    "{ git push; }",
    "(git push)",
    "! git push",
]

# Commands that MUST be allowed (script exits 0).
SAFE_CASES = [
    "git status",
    "git.exe status",
    "env git status",
    "command git log",
    "sudo git status",
    "grep -n 'git push' README.md",
    "git --no-pager status",
    "git --dry-run log",
    "git --verbose log",
    "git --force status",
    "git --git-dir /x status",
    "git --git-dir=/x status",
    "git --no-pager --dry-run status",
    "git --no-pager --git-dir /x status",
    "git --config list",
    "git --git-dir /x config list",
    "git --no-pager --config list",
    "git --no-pager",
    "git --force",
    # Safe git inside control flow.
    "for i in 1; do git status; done",
    "if git status; then true; fi",
    "while true; do git status; done",
    "{ git status; }",
]


def _run(command):
    """Run the guardrail with one command on stdin; return the exit code."""
    payload = json.dumps({"tool_input": {"command": command}})
    proc = subprocess.run(
        ["bash", SCRIPT],
        input=payload,
        capture_output=True,
        text=True,
    )
    return proc.returncode


def test_block_cases():
    for cmd in BLOCK_CASES:
        assert _run(cmd) == 2, f"expected block (exit 2) for: {cmd!r}"


def test_safe_cases():
    for cmd in SAFE_CASES:
        assert _run(cmd) == 0, f"expected allow (exit 0) for: {cmd!r}"
