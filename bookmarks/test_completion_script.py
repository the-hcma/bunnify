"""The bash completion script completes ``spotty-bunny`` and its ``links`` actions."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

SCRIPT = Path(__file__).resolve().parent.parent / "etc" / "bunnify-completion"


def _complete(*words: str) -> list[str]:
    """What Tab offers after ``words`` (the last word is the one being typed)."""
    quoted = " ".join(shlex.quote(word) for word in words)
    program = (
        f"source {shlex.quote(str(SCRIPT))}; COMP_WORDS=({quoted}); "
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


class CompletionHelperTests(SimpleTestCase):
    def test_a_path_with_an_apostrophe_still_loads(self) -> None:
        if sys.platform == "win32" or shutil.which("bash") is None:
            self.skipTest("needs bash")
        with tempfile.TemporaryDirectory() as tmp:
            odd = Path(tmp) / "O'Brien" / "bunnify-completion"
            odd.parent.mkdir()
            shutil.copy(SCRIPT, odd)
            with mock.patch("bookmarks.test_completion_script.SCRIPT", odd):
                self.assertEqual(_complete("bunnify", "spotty-bunny", "li"), ["links"])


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

    def test_global_options_may_sit_anywhere(self) -> None:
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "--color", "never", "links", ""),
            ["install", "status", "uninstall"],
        )
        self.assertEqual(
            _complete("bunnify", "--color", "never", "spotty-bunny", "links", "st"),
            ["status"],
        )
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "--env-file=x", "li"), ["links"]
        )
        # Bash's default word breaks split `--env-file=x` into three words.
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "--env-file", "=", "x", "li"),
            ["links"],
        )
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "--env-file", "=", "x", "links", ""),
            ["install", "status", "uninstall"],
        )
        self.assertEqual(
            _complete("bunnify", "--color", "=", "never", "spotty-bunny", "li"),
            ["links"],
        )

    def test_an_option_value_is_still_completed_after_spotty_bunny(self) -> None:
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "--color", "al"), ["always"]
        )

    def test_links_takes_only_one_action(self) -> None:
        self.assertEqual(
            _complete("bunnify", "spotty-bunny", "links", "status", ""), []
        )

    def test_other_commands_offer_nothing(self) -> None:
        self.assertEqual(_complete("bunnify", "spotty-bunny", "status", ""), [])
        self.assertEqual(_complete("bunnify", "route", ""), [])
