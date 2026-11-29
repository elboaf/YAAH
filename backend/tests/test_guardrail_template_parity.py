"""The bundled guardrail template must ship byte-for-byte identical to the
live install it is copied from.

The skill (git-guardrails-claude-code) tells the agent to copy
`scripts/block-dangerous-git.sh` into `.claude/hooks/`. If the bundled template
drifts from the live install, every fresh workspace ships the weaker parser.
This test asserts the two artifacts are identical so the drift cannot recur.

Run: pytest backend/tests/test_guardrail_template_parity.py
"""
import os

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BUNDLED = os.path.join(
    REPO_ROOT,
    "bundled_skills",
    "git-guardrails-claude-code",
    "scripts",
    "block-dangerous-git.sh",
)

LIVE_INSTALL = os.path.join(
    REPO_ROOT, os.pardir, ".claude", "hooks", "block-dangerous-git.sh"
)


def test_bundled_template_matches_live_install():
    with open(BUNDLED, "r", encoding="utf-8") as fh:
        bundled = fh.read()
    with open(LIVE_INSTALL, "r", encoding="utf-8") as fh:
        live = fh.read()
    # Normalize line endings: the live install ships CRLF, the template LF.
    # The *content* must be identical after that normalization.
    assert bundled.replace("\r\n", "\n") == live.replace("\r\n", "\n")


def test_bundled_template_uses_python_subcommand_parser():
    # A fresh install copies the bundled template, so it must contain the
    # subcommand parser (not the old substring grep), or fresh installs ship
    # the weaker guard.
    with open(BUNDLED, "r", encoding="utf-8") as fh:
        bundled = fh.read()
    assert "python3" in bundled
    assert "_split_commands" in bundled or "_git_sub" in bundled
