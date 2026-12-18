"""Unit tests for Spotty Bunny shell-style interactive history search."""

from __future__ import annotations

import shutil
import subprocess
from unittest.mock import patch

from django.test import SimpleTestCase

from app.spotty_bunny_edit import is_history_search_key
from app.spotty_bunny_history import HistoryNavigator
from app.spotty_bunny_search import (
    HISTORY_SEARCH_EMPTY_STATUS,
    HISTORY_SEARCH_NO_MATCH_STATUS,
    HISTORY_SEARCH_STATUS,
    HistorySearchSession,
    deduplicate_recent_first,
    filter_candidates,
    filter_with_builtin,
    filter_with_fzf,
)


class DeduplicateRecentFirstTests(SimpleTestCase):
    def test_empty(self) -> None:
        self.assertEqual(deduplicate_recent_first([]), [])

    def test_keeps_most_recent_and_skips_blank_lines(self) -> None:
        lines = ["gh", "", "   ", "az", "gh ", "pr bunnify 1", "az"]
        self.assertEqual(
            deduplicate_recent_first(lines),
            ["az", "pr bunnify 1", "gh"],
        )


class FilterWithBuiltinTests(SimpleTestCase):
    def test_blank_query_preserves_order(self) -> None:
        items = ["pr bunnify 2", "az", "gh"]
        self.assertEqual(filter_with_builtin(items, ""), items)
        self.assertEqual(filter_with_builtin(items, "   "), items)

    def test_empty_candidates(self) -> None:
        self.assertEqual(filter_with_builtin([], "gh"), [])

    def test_multi_token_and_case_insensitive(self) -> None:
        items = ["prbc bunnify 42", "prbc home 10", "gh bunnify"]
        self.assertEqual(filter_with_builtin(items, "BUN PRBC"), ["prbc bunnify 42"])

    def test_no_match(self) -> None:
        self.assertEqual(filter_with_builtin(["az", "gh"], "xyz"), [])

    def test_subsequence_match_supported(self) -> None:
        items = ["prbc bunnify", "az"]
        self.assertEqual(filter_with_builtin(items, "pbn"), ["prbc bunnify"])

    def test_substring_outranks_subsequence(self) -> None:
        items = ["b-x-u-x-n", "my bun query"]
        self.assertEqual(
            filter_with_builtin(items, "bun"),
            ["my bun query", "b-x-u-x-n"],
        )

    def test_ties_preserve_recency(self) -> None:
        items = ["gh alpha", "gh beta"]
        self.assertEqual(filter_with_builtin(items, "gh"), ["gh alpha", "gh beta"])

    def test_word_boundary_outranks_mid_word(self) -> None:
        items = ["foobar", "foo bar"]
        self.assertEqual(filter_with_builtin(items, "bar"), ["foo bar", "foobar"])

    def test_later_word_boundary_subsequence_outranks_earlier_mid_word(self) -> None:
        self.assertEqual(
            filter_with_builtin(["xbxx b-n", "b--n"], "bn"),
            ["xbxx b-n", "b--n"],
        )

    def test_later_word_boundary_substring_outranks_earlier_mid_word(self) -> None:
        self.assertEqual(
            filter_with_builtin(["xbar", "xxxxbar bar"], "bar"),
            ["xxxxbar bar", "xbar"],
        )
        self.assertEqual(
            filter_with_builtin(["xxxxxxxx bar", "xxbar bar"], "bar"),
            ["xxbar bar", "xxxxxxxx bar"],
        )


class FilterWithFzfTests(SimpleTestCase):
    def test_empty_inputs_skip_subprocess(self) -> None:
        with patch("app.spotty_bunny_search.subprocess.run") as run:
            self.assertEqual(filter_with_fzf([], "gh", fzf_bin="/usr/bin/fzf"), [])
            self.assertEqual(
                filter_with_fzf(["gh"], "  ", fzf_bin="/usr/bin/fzf"), ["gh"]
            )
        run.assert_not_called()

    def test_error_exit_returns_none(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=2, stdout="", stderr="err"
        )
        with patch("app.spotty_bunny_search.subprocess.run", return_value=completed):
            self.assertIsNone(filter_with_fzf(["gh"], "g", fzf_bin="/usr/bin/fzf"))

    def test_missing_binary_returns_none(self) -> None:
        self.assertIsNone(filter_with_fzf(["gh"], "g", fzf_bin=""))
        with patch("app.spotty_bunny_search.shutil.which", return_value=None):
            self.assertIsNone(filter_with_fzf(["gh"], "g"))

    def test_no_match_exit_one_returns_empty_list(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr=""
        )
        with patch("app.spotty_bunny_search.subprocess.run", return_value=completed):
            self.assertEqual(filter_with_fzf(["gh"], "zzz", fzf_bin="/usr/bin/fzf"), [])

    def test_oserror_and_timeout_return_none(self) -> None:
        with patch(
            "app.spotty_bunny_search.subprocess.run", side_effect=OSError("missing")
        ):
            self.assertIsNone(filter_with_fzf(["gh"], "g", fzf_bin="/usr/bin/fzf"))
        with patch(
            "app.spotty_bunny_search.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="fzf", timeout=1.0),
        ):
            self.assertIsNone(filter_with_fzf(["gh"], "g", fzf_bin="/usr/bin/fzf"))
        with patch(
            "app.spotty_bunny_search.subprocess.run",
            side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
        ):
            self.assertIsNone(filter_with_fzf(["gh"], "g", fzf_bin="/usr/bin/fzf"))

    def test_real_fzf_smoke_if_installed(self) -> None:
        binary = shutil.which("fzf")
        if not binary:
            self.skipTest("fzf not installed")
        result = filter_with_fzf(["prbc bunnify", "az", "entra"], "bun", fzf_bin=binary)
        self.assertEqual(result, ["prbc bunnify"])

    def test_success_parses_nul_delimited_output(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="prbunnify\0gh\0injected\0gh\0", stderr=""
        )
        with (
            patch.dict(
                "app.spotty_bunny_search.os.environ",
                {
                    "FZF_DEFAULT_OPTS": "--print-query --exact",
                    "FZF_DEFAULT_OPTS_FILE": "/tmp/fzf-opts",
                    "KEEP_ME": "1",
                },
                clear=True,
            ),
            patch(
                "app.spotty_bunny_search.subprocess.run", return_value=completed
            ) as run,
        ):
            result = filter_with_fzf(
                ["gh", "pr\0bunnify", "az"], "b", fzf_bin="/usr/bin/fzf", timeout_s=0.5
            )
        self.assertEqual(result, ["pr\0bunnify", "gh"])
        run.assert_called_once_with(
            [
                "/usr/bin/fzf",
                "--read0",
                "--print0",
                "--tiebreak=index",
                "--filter",
                "b",
            ],
            input="gh\0prbunnify\0az\0",
            capture_output=True,
            encoding="utf-8",
            env={"KEEP_ME": "1"},
            text=True,
            check=False,
            timeout=0.5,
        )


class FilterCandidatesTests(SimpleTestCase):
    def test_does_not_fall_back_when_fzf_returns_empty(self) -> None:
        with (
            patch("app.spotty_bunny_search.filter_with_fzf", return_value=[]),
            patch("app.spotty_bunny_search.filter_with_builtin") as builtin,
        ):
            self.assertEqual(filter_candidates(["gh"], "g"), [])
        builtin.assert_not_called()

    def test_falls_back_to_builtin_when_fzf_returns_none(self) -> None:
        with patch("app.spotty_bunny_search.filter_with_fzf", return_value=None):
            self.assertEqual(filter_candidates(["az", "gh"], "g"), ["gh"])

    def test_uses_fzf_result_when_available(self) -> None:
        with patch("app.spotty_bunny_search.filter_with_fzf", return_value=["gh"]):
            self.assertEqual(filter_candidates(["az", "gh"], "g"), ["gh"])


class HistorySearchKeyTests(SimpleTestCase):
    def test_ctrl_r_matches_only_bare_control(self) -> None:
        self.assertTrue(
            is_history_search_key("r", command=False, control=True, option=False)
        )
        self.assertTrue(
            is_history_search_key("R", command=False, control=True, option=False)
        )
        self.assertFalse(
            is_history_search_key("r", command=False, control=False, option=False)
        )
        self.assertFalse(
            is_history_search_key("r", command=True, control=True, option=False)
        )
        self.assertFalse(
            is_history_search_key("r", command=False, control=True, option=True)
        )
        self.assertFalse(
            is_history_search_key(
                "r", command=False, control=True, option=False, shift=True
            )
        )
        self.assertFalse(
            is_history_search_key("g", command=False, control=True, option=False)
        )
        self.assertFalse(
            is_history_search_key("", command=False, control=True, option=False)
        )


class HistorySearchSessionTests(SimpleTestCase):
    def test_accept_empty_stays_active(self) -> None:
        session = HistorySearchSession()
        session.start(["az"], draft="")
        seq, needs_async = session.update_query("zzz")
        self.assertTrue(needs_async)
        self.assertTrue(session.apply_results(seq, "zzz", []))
        self.assertEqual(session.status_text(), HISTORY_SEARCH_NO_MATCH_STATUS)
        self.assertIsNone(session.accept())
        self.assertTrue(session.active)

    def test_empty_history_status(self) -> None:
        session = HistorySearchSession()
        self.assertEqual(session.status_text(), "")
        _seq, needs_async = session.start([], draft="")
        self.assertFalse(needs_async)
        self.assertEqual(session.status_text(), HISTORY_SEARCH_EMPTY_STATUS)

    def test_history_navigator_lines_property(self) -> None:
        nav = HistoryNavigator(["a", "b"])
        self.assertEqual(nav.lines, ("a", "b"))

    def test_navigation_cycle_accept_and_cancel(self) -> None:
        session = HistorySearchSession()
        seq, needs_async = session.start(["one", "two", "three"], draft="")
        self.assertEqual(seq, 1)
        self.assertFalse(needs_async)
        self.assertEqual(session.matches, ["three", "two", "one"])
        self.assertEqual(session.status_text(), HISTORY_SEARCH_STATUS)
        self.assertEqual([r.insert for r in session.rows()], ["three", "two", "one"])

        self.assertEqual(session.move("moveDown:"), 1)
        self.assertEqual(session.selected(), "two")
        self.assertEqual(session.cycle_next(), 2)
        self.assertEqual(session.cycle_next(), 0)
        self.assertEqual(session.move("moveUp:"), 0)

        self.assertEqual(session.accept(), "three")
        self.assertFalse(session.active)
        self.assertIsNone(session.selected())

        session.start(["one", "two"], draft="typed")
        self.assertEqual(session.cancel(), "typed")
        self.assertFalse(session.active)

    def test_stale_results_rejected(self) -> None:
        session = HistorySearchSession()
        seq1, needs_async = session.start(["one", "two"], draft="o")
        self.assertTrue(needs_async)
        seq2, _ = session.update_query("on")
        self.assertFalse(session.apply_results(seq1, "o", ["one", "two"]))
        self.assertFalse(session.apply_results(seq2, "o", ["one", "two"]))
        self.assertTrue(session.apply_results(seq2, "on", ["one"]))
        self.assertEqual(session.matches, ["one"])

        session.reset()
        self.assertFalse(session.apply_results(seq2, "on", ["one"]))

    def test_update_query_clears_matches_while_async(self) -> None:
        session = HistorySearchSession()
        session.start(["az", "gh"], draft="")
        session.move("moveDown:")
        self.assertEqual(session.selected_index, 1)
        _seq, needs_async = session.update_query("a")
        self.assertTrue(needs_async)
        self.assertEqual(session.matches, [])
        self.assertEqual(session.selected_index, 0)
        self.assertIsNone(session.accept())
        self.assertTrue(session.active)
