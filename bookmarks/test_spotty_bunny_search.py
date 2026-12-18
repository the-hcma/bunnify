"""Unit tests for Spotty Bunny shell-style interactive history search."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from unittest.mock import MagicMock, patch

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
from app.spotty_bunny_win32_app import (
    VK_DOWN,
    VK_ESCAPE,
    VK_R,
    VK_RETURN,
    VK_TAB,
    VK_UP,
    SpottyBunnyWin32Controller,
    _subclass_edit_control,
    _win32_bare_control_down,
)


class _ImmediateIo:
    def submit(
        self, work: Callable[[], object], on_done: Callable[[object], None]
    ) -> None:
        try:
            result = work()
        except BaseException as exc:
            result = exc
        on_done(result)


class _ManualIo:
    def __init__(self) -> None:
        self.pending: list[tuple[Callable[[], object], Callable[[object], None]]] = []

    def run_index(self, index: int) -> None:
        work, on_done = self.pending[index]
        on_done(work())

    def submit(
        self, work: Callable[[], object], on_done: Callable[[object], None]
    ) -> None:
        self.pending.append((work, on_done))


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
            args=[], returncode=0, stdout="pr bunnify\0gh\0", stderr=""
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
        self.assertEqual(result, ["pr bunnify", "gh"])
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


class Win32HistorySearchTests(SimpleTestCase):
    def _make_controller(
        self,
        history: list[str],
        *,
        io: object | None = None,
    ) -> tuple[SpottyBunnyWin32Controller, dict[str, object]]:
        state: dict[str, object] = {
            "rows": [],
            "index": 0,
            "status": "",
            "visible": False,
        }
        with patch(
            "app.spotty_bunny_win32_app.load_history_lines", return_value=history
        ):
            controller = SpottyBunnyWin32Controller(
                set_status_text=lambda text: state.__setitem__("status", text),
                set_completion_rows=lambda rows: state.__setitem__(
                    "rows", [r.insert for r in rows]
                ),
                set_window_visible=lambda vis: state.__setitem__("visible", vis),
                io=io if io is not None else _ImmediateIo(),
            )
            controller._history_matcher = filter_with_builtin
            controller._load_completer_async = MagicMock()
            controller._refresh_update_status = MagicMock()
            controller.set_completion_index = lambda idx: state.__setitem__(
                "index", idx
            )
            controller.focus_field = MagicMock()
            controller.show()
        return controller, state

    def test_ctrl_r_ignored_when_alt_or_shift_held(self) -> None:
        controller, state = self._make_controller(["az"])
        self.assertFalse(controller.handle_edit_keydown(VK_R, control=True, alt=True))
        self.assertFalse(controller.handle_edit_keydown(VK_R, control=True, shift=True))
        self.assertFalse(controller._history_search.active)
        self.assertEqual(state["rows"], [])

    def test_ctrl_r_ignored_when_hidden(self) -> None:
        controller, state = self._make_controller(["az"])
        controller.hide()
        controller.start_history_search()
        self.assertFalse(controller._history_search.active)
        self.assertEqual(state["rows"], [])

    def test_escape_cancels_search_before_hiding(self) -> None:
        controller, state = self._make_controller(["az", "gh"])
        controller.set_field_text("g")
        self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
        self.assertTrue(controller._history_search.active)
        self.assertEqual(state["rows"], ["gh"])

        self.assertTrue(controller.handle_edit_keydown(VK_ESCAPE))
        self.assertTrue(controller.visible)
        self.assertFalse(controller._history_search.active)
        self.assertEqual(controller.get_field_text(), "g")
        self.assertEqual(state["rows"], [])
        self.assertEqual(state["status"], "")

        self.assertTrue(controller.handle_edit_keydown(VK_ESCAPE))
        self.assertFalse(controller.visible)

    def test_enter_accepts_and_submits_while_tab_edits(self) -> None:
        controller, state = self._make_controller(["az", "gh", "pr bunnify"])
        controller._submit_query = MagicMock()
        self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
        self.assertEqual(state["rows"], ["pr bunnify", "gh", "az"])

        self.assertTrue(controller.handle_edit_keydown(VK_DOWN))
        self.assertEqual(state["index"], 1)
        self.assertEqual(controller.get_field_text(), "")

        self.assertTrue(controller.handle_edit_keydown(VK_TAB))
        self.assertFalse(controller._history_search.active)
        self.assertEqual(controller.get_field_text(), "gh")
        controller._submit_query.assert_not_called()

        controller.set_field_text("")
        self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
        self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
        self.assertEqual(state["index"], 1)
        self.assertTrue(controller.handle_edit_keydown(VK_UP))
        self.assertEqual(state["index"], 0)
        self.assertTrue(controller.handle_edit_keydown(VK_RETURN))
        self.assertFalse(controller._history_search.active)
        self.assertEqual(controller.get_field_text(), "pr bunnify")
        controller._submit_query.assert_called_once_with()

    def test_incremental_typing_and_stale_async_results(self) -> None:
        io = _ManualIo()
        controller, state = self._make_controller(["az", "gh", "pr bunnify"], io=io)
        self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
        self.assertEqual(state["rows"], ["pr bunnify", "gh", "az"])

        controller.set_field_text("p")
        controller.handle_field_changed()
        controller.set_field_text("zzz")
        controller.handle_field_changed()

        # Run the newer query first, then the stale one.
        self.assertIsNone(controller._history_search.accept())
        io.run_index(1)
        self.assertEqual(state["rows"], [])
        self.assertEqual(state["status"], HISTORY_SEARCH_NO_MATCH_STATUS)
        io.run_index(0)
        self.assertEqual(state["rows"], [])

    def test_pending_completion_cannot_overwrite_history_search(self) -> None:
        from app.spotty_bunny_complete import CompletionRow

        io = _ManualIo()
        controller, state = self._make_controller(["az", "gh"], io=io)
        controller._completer = MagicMock()
        controller.set_field_text("g")
        with patch(
            "app.spotty_bunny_win32_app.completions_for",
            return_value=[CompletionRow(insert="gmail", meta="", start_position=-1)],
        ):
            controller.handle_edit_keydown(VK_TAB)
            self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
            # History search finishes (1), then the earlier Tab completion lands (0).
            io.run_index(1)
            self.assertEqual(state["rows"], ["gh"])
            io.run_index(0)
        self.assertEqual(state["rows"], ["gh"])
        self.assertTrue(controller._history_search.active)

    def test_listbox_click_selects_without_overwriting_query(self) -> None:
        controller, state = self._make_controller(["az", "gh"])
        controller.start_history_search()
        controller.set_field_text("")
        controller.handle_completion_selected(1)
        self.assertEqual(state["index"], 1)
        self.assertEqual(controller.get_field_text(), "")
        controller.focus_field.assert_called_once_with()

    def test_normal_up_down_history_unchanged(self) -> None:
        controller, _state = self._make_controller(["az", "gh"])
        self.assertTrue(controller.handle_edit_keydown(VK_UP))
        self.assertEqual(controller.get_field_text(), "gh")
        self.assertTrue(controller.handle_edit_keydown(VK_DOWN))
        self.assertEqual(controller.get_field_text(), "")

    def test_subclass_edit_control_forwards_control_modifier(self) -> None:
        win32gui = MagicMock()
        win32gui.SetWindowLong.return_value = "orig"
        win32con = MagicMock()
        win32con.WM_KEYDOWN = 0x0100
        win32con.WM_PAINT = 0x000F
        win32con.GWL_WNDPROC = -4
        controller, _state = self._make_controller([])
        controller.handle_edit_keydown = MagicMock(return_value=True)
        _subclass_edit_control(
            1,
            controller,
            is_control_down=lambda: True,
            win32gui=win32gui,
            win32con=win32con,
        )
        wndproc = win32gui.SetWindowLong.call_args.args[2]
        self.assertEqual(wndproc(1, win32con.WM_KEYDOWN, VK_R, 0), 0)
        controller.handle_edit_keydown.assert_called_once_with(VK_R, control=True)

    def test_macos_table_selection_change_updates_history_index(self) -> None:
        try:
            from app.spotty_bunny_app import SpottyBunnyController
        except ImportError:
            self.skipTest("AppKit not available")
        controller = MagicMock()
        controller._history_search = HistorySearchSession()
        controller._history_search.start(["az", "gh", "pr"], draft="")
        controller.table = MagicMock()
        controller.table.selectedRow.return_value = 2
        SpottyBunnyController.pyobjc_instanceMethods.tableViewSelectionDidChange_(
            controller, None
        )
        self.assertEqual(controller._history_search.selected_index, 2)
        self.assertEqual(controller._history_search.selected(), "az")

    def test_win32_bare_control_down(self) -> None:
        win32con = MagicMock(VK_CONTROL=0x11, VK_MENU=0x12, VK_SHIFT=0x10)
        for pressed, expected in (
            ({0x11}, True),
            (set(), False),
            ({0x11, 0x12}, False),  # AltGr / Ctrl+Alt
            ({0x11, 0x10}, False),  # Ctrl+Shift
        ):
            win32api = MagicMock()
            win32api.GetKeyState.side_effect = lambda vk, p=pressed: (
                0x8000 if vk in p else 0
            )
            self.assertEqual(
                _win32_bare_control_down(win32api=win32api, win32con=win32con),
                expected,
            )
