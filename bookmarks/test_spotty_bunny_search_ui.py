"""Controller-level unit tests for Spotty Bunny interactive history search."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from app.spotty_bunny_complete import CompletionRow
from app.spotty_bunny_search import (
    HISTORY_SEARCH_NO_MATCH_STATUS,
    HISTORY_SEARCH_STATUS,
    HistorySearchSession,
    filter_with_builtin,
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


class MacOSHistorySearchTests(SimpleTestCase):
    def _controller_cls(self):
        try:
            from app.spotty_bunny_app import SpottyBunnyController
        except ImportError:
            self.skipTest("AppKit not available")
        return SpottyBunnyController

    def test_completer_loaded_and_resolve_error_preserve_history_search(self) -> None:
        cls = self._controller_cls()
        controller = MagicMock()
        controller._history_search = HistorySearchSession()
        controller._history_search.start(["gh"], draft="")
        controller._resolve_seq = 1
        with patch("app.spotty_bunny_app._run_on_main", side_effect=lambda fn: fn()):
            cls._completer_loaded(controller, (MagicMock(), "http://x", []))
            cls._completer_loaded(controller, RuntimeError("boom"))
            cls._resolve_ready(controller, RuntimeError("nope"), seq=1)
        controller._set_status.assert_not_called()
        controller._hide_completions.assert_not_called()
        controller._maybe_offer_gh_install.assert_not_called()

    def test_completions_ready_ignored_during_history_search(self) -> None:
        cls = self._controller_cls()
        controller = MagicMock()
        controller.visible = True
        controller.field.stringValue.return_value = "g"
        controller._completion_prefix = "g"
        controller._completion_seq = 1
        controller._history_search = HistorySearchSession()
        controller._history_search.start(["gh"], draft="g")
        rows = [CompletionRow(insert="gmail", meta="", start_position=-1)]
        with patch("app.spotty_bunny_app._run_on_main", side_effect=lambda fn: fn()):
            cls._completions_ready(controller, (rows, None), seq=1)
        controller._show_completions.assert_not_called()

    def test_on_text_changed_async_clears_visible_rows(self) -> None:
        cls = self._controller_cls()
        controller = MagicMock()
        controller._history_search = HistorySearchSession()
        controller._history_search.start(["az", "gh"], draft="")
        controller._history_search.move("moveDown:")
        cls._on_history_search_text_changed(controller, "a")
        controller._hide_completions.assert_called_once_with()
        controller._set_status.assert_called_once_with(HISTORY_SEARCH_STATUS)
        controller._submit_history_search.assert_called_once()
        self.assertEqual(controller._history_search.matches, [])
        self.assertEqual(controller._history_search.selected_index, 0)

    def test_start_history_search_ignored_when_resolving(self) -> None:
        cls = self._controller_cls()
        controller = MagicMock()
        controller.visible = True
        controller._resolving = True
        controller._history_search = HistorySearchSession()
        cls.pyobjc_instanceMethods.startHistorySearch_(controller, None)
        self.assertFalse(controller._history_search.active)

    def test_table_selection_change_updates_history_index(self) -> None:
        cls = self._controller_cls()
        controller = MagicMock()
        controller._history_search = HistorySearchSession()
        controller._history_search.start(["az", "gh", "pr"], draft="")
        controller.table = MagicMock()
        controller.table.selectedRow.return_value = 2
        cls.pyobjc_instanceMethods.tableViewSelectionDidChange_(controller, None)
        self.assertEqual(controller._history_search.selected_index, 2)
        self.assertEqual(controller._history_search.selected(), "az")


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

    def test_ctrl_r_ignored_when_hidden_or_resolving(self) -> None:
        controller, state = self._make_controller(["az"])
        controller._resolving = True
        controller.start_history_search()
        self.assertFalse(controller._history_search.active)
        controller._resolving = False
        controller.hide()
        controller.start_history_search()
        self.assertFalse(controller._history_search.active)
        self.assertEqual(state["rows"], [])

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

    def test_incremental_typing_clears_stale_rows_and_ignores_old_results(self) -> None:
        io = _ManualIo()
        controller, state = self._make_controller(["az", "gh", "pr bunnify"], io=io)
        self.assertTrue(controller.handle_edit_keydown(VK_R, control=True))
        self.assertEqual(state["rows"], ["pr bunnify", "gh", "az"])

        controller.set_field_text("p")
        controller.handle_field_changed()
        self.assertEqual(state["rows"], [])
        self.assertEqual(state["status"], HISTORY_SEARCH_STATUS)
        self.assertIsNone(controller._history_search.accept())

        controller.set_field_text("zzz")
        controller.handle_field_changed()

        # Run the newer query first, then the stale one.
        io.run_index(1)
        self.assertEqual(state["rows"], [])
        self.assertEqual(state["status"], HISTORY_SEARCH_NO_MATCH_STATUS)
        io.run_index(0)
        self.assertEqual(state["rows"], [])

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

    def test_pending_completion_cannot_overwrite_history_search(self) -> None:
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

    def test_resolve_error_preserves_active_history_search(self) -> None:
        controller, state = self._make_controller(["az", "gh"])
        controller.start_history_search()
        controller._resolve_seq = 1
        controller._resolving = True
        controller._pending_resolves[1] = RuntimeError("nope")
        controller.handle_resolve_ready(1)
        self.assertFalse(controller._resolving)
        self.assertTrue(controller._history_search.active)
        self.assertEqual(state["rows"], ["gh", "az"])
        self.assertEqual(state["status"], HISTORY_SEARCH_STATUS)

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
