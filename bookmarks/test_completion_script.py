"""The bash completion script completes ``spotty-bunny`` and its ``links`` actions."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

SCRIPT = Path(__file__).resolve().parent.parent / "etc" / "bunnify-completion"


def _complete(*words: str) -> list[str]:
    """What Tab offers after ``words`` (the last word is the one being typed)."""
    quoted = " ".join(f"'{word}'" for word in words)
    program = (
        f"source '{SCRIPT}'; COMP_WORDS=({quoted}); "
        "COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 )); COMPREPLY=(); "
        '_bunnify_completion; printf "%s\\n" "${COMPREPLY[@]}"'
    )
    done = subprocess.run(
        [shutil.which("bash") or "bash", "-c", program],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    return done.stdout.split()


class CompletionScriptTests(SimpleTestCase):
    def setUp(self) -> None:
        if sys.platform == "win32" or shutil.which("bash") is None:
            self.skipTest("needs bash")

    def test_spotty_bunny_subcommands_include_links(self) -> None:
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", ""),
            ["doctor", "hotkey", "install", "links", "status", "uninstall", "upgrade"],
        )
        self.assertEqual(_complete("bunnify", "spotty-bunny", "li"), ["links"])

    def test_links_actions(self) -> None:
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "links", ""),
            ["install", "status", "uninstall"],
        )
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "links", "un"), ["uninstall"]
        )

    def test_other_commands_offer_nothing(self) -> None:
        self.assertEqual(_complete("bunnify", "spotty-bunny", "status", ""), [])
        self.assertEqual(_complete("bunnify", "route", ""), [])
