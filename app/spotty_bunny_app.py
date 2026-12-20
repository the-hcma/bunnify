# pyright: reportMissingImports=false
"""Spotty Bunny macOS UI (PyObjC). Imported only after Cocoa/Quartz are available."""

from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from functools import cache, partial
from pathlib import Path

import objc
from ApplicationServices import AXIsProcessTrusted
from Cocoa import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSAlertStyleWarning,
    NSApp,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSBezelStyleShadowlessSquare,
    NSButton,
    NSColor,
    NSEvent,
    NSEventModifierFlagCommand,
    NSEventModifierFlagControl,
    NSEventModifierFlagDeviceIndependentFlagsMask,
    NSEventModifierFlagOption,
    NSEventModifierFlagShift,
    NSEventTypeApplicationDefined,
    NSFloatingWindowLevel,
    NSFocusRingTypeNone,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSImageScaleProportionallyUpOrDown,
    NSLayoutManager,
    NSLineBreakByClipping,
    NSLineBreakByWordWrapping,
    NSMakeRect,
    NSMakeSize,
    NSMenu,
    NSMenuItem,
    NSMutableParagraphStyle,
    NSObject,
    NSPanel,
    NSParagraphStyleAttributeName,
    NSScreen,
    NSScrollView,
    NSSelectionAffinityUpstream,
    NSStringDrawingUsesFontLeading,
    NSStringDrawingUsesLineFragmentOrigin,
    NSTableColumn,
    NSTableView,
    NSTextAlignmentCenter,
    NSTextAlignmentLeft,
    NSTextField,
    NSTextFieldCell,
    NSView,
    NSViewHeightSizable,
    NSViewWidthSizable,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
    NSWorkspace,
    NSWorkspaceDidWakeNotification,
)
from Foundation import (
    NSAttributedString,
    NSIndexSet,
    NSMakeRange,
    NSMutableAttributedString,
    NSOperationQueue,
    NSRunLoop,
    NSRunLoopCommonModes,
    NSThread,
    NSTimer,
)
from PyObjCTools import MachSignals
from Quartz import (
    CFMachPortCreateRunLoopSource,
    CFMachPortInvalidate,
    CFRunLoopAddSource,
    CFRunLoopGetCurrent,
    CFRunLoopRemoveSource,
    CGEventGetFlags,
    CGEventGetIntegerValueField,
    CGEventMaskBit,
    CGEventSourceKeyState,
    CGEventSourceSecondsSinceLastEventType,
    CGEventTapCreate,
    CGEventTapEnable,
    CGEventTapIsEnabled,
    CGPreflightListenEventAccess,
    CGRequestListenEventAccess,
    kCFRunLoopCommonModes,
    kCGEventFlagMaskAlternate,
    kCGEventFlagMaskCommand,
    kCGEventFlagMaskControl,
    kCGEventFlagMaskSecondaryFn,
    kCGEventFlagMaskShift,
    kCGEventFlagsChanged,
    kCGEventKeyDown,
    kCGEventKeyUp,
    kCGEventSourceStateHIDSystemState,
    kCGEventTapDisabledByTimeout,
    kCGEventTapDisabledByUserInput,
    kCGEventTapOptionListenOnly,
    kCGHeadInsertEventTap,
    kCGHIDEventTap,
    kCGKeyboardEventKeycode,
    kCGSessionEventTap,
)

from app.cli import open_url
from app.client import fetch_key_entries, fetch_suggestions
from app.coherence import ServerSkew, spotty_self_stale
from app.config import load_spotty_bunny_hotkey, resolve_base_url
from app.default_browser_guard import (
    BUTTONS_IN_ORDER,
    FIRST_CHECK_DELAY_S,
    POLL_INTERVAL_S,
    SETTINGS_URL,
    Choice,
    Handlers,
    Outcome,
    choice_for_button,
    question,
    run_check,
)
from app.github_complete import (
    bootstrap_github_completion_cache,
    can_offer_gh_install,
    entries_need_github_completion,
    gh_install_guidance,
    gh_is_available,
    github_completion_unavailable_message,
    github_token_from_environ,
    install_gh_via_homebrew,
    resolve_github_token,
    warn_github_completion,
)
from app.spotty_bunny_about import (
    apply_spotty_chrome,
    build_about_panel,
    position_about_panel,
)
from app.spotty_bunny_about_info import load_about_runtime_info
from app.spotty_bunny_agent import (
    AGENT_LABEL,
    bootout_loaded_agent,
    install_agent,
    is_agent_installed,
    refresh_agent_plist,
    uninstall_agent,
)
from app.spotty_bunny_cli import SpottyBunnyEventTapError
from app.spotty_bunny_complete import (
    CompletionRow,
    apply_completion,
    completion_browse_all,
    completion_navigation_disposition,
    completion_row_after_selector,
    completion_still_current,
    completion_table_should_show,
    completions_for,
    field_editor_selector_name,
    github_param_completion_blocked_message,
    is_completion_navigation_selector,
    is_tab_completion_selector,
    make_spotty_completer,
    should_auto_insert_completion,
    surface_blocked_github_completion,
)
from app.spotty_bunny_edit import (
    edit_action_for_key,
    edit_command_modifiers_ok,
    is_history_search_key,
    is_line_navigation_selector,
    is_line_start_selector,
    line_navigation_modifies_selection,
    line_navigation_selected_range,
)
from app.spotty_bunny_grant import (
    InterpreterIdentity,
    RuntimeGrant,
    describe_interpreter,
    diagnose_grant,
    grant_blocks_tap_keepalive,
    interpreter_for_running_overlay,
    process_executable,
    read_recorded_grant,
    runtime_grant_due,
    write_runtime_grant,
)
from app.spotty_bunny_history import (
    HistoryNavigator,
    append_history_line,
    apply_history_selector,
    load_history_lines,
)
from app.spotty_bunny_hotkey import (
    CONTROL_CHORD_KEYS,
    ESCAPE_KEYCODE,
    PAGE_DOWN_KEYCODE,
    PAGE_UP_KEYCODE,
    TAB_KEYCODE,
    ChordKeys,
    ChordTracker,
    apply_control_event,
    describe_key,
    page_selector_for_keycode,
    resolve_chord_keys,
)
from app.spotty_bunny_icon import make_spotty_bunny_icon
from app.spotty_bunny_io import ThreadIo
from app.spotty_bunny_keyboard import has_external_keyboard
from app.spotty_bunny_menu import (
    CHECK_FOR_UPDATES_STATUS,
    INSTALL_STATUS,
    UNINSTALL_INFORMATIVE,
    UNINSTALL_MENU_TITLE,
    UPGRADE_STATUS,
    logo_menu_specs,
)
from app.spotty_bunny_quit import (
    WAKE_EVENT_SELECTOR,
    post_application_wake_event,
    quit_ns_app,
)
from app.spotty_bunny_resolve import (
    lookup_resolved,
    open_resolved,
    resolve_still_current,
)
from app.spotty_bunny_search import (
    HISTORY_SEARCH_STATUS,
    HistorySearchSession,
    filter_candidates,
)
from app.spotty_bunny_status import (
    SHORTCUTS_LOAD_FAILED,
    canned_spotty_bunny_status_lines,
    format_spotty_bunny_status,
    status_text_runs,
    wrap_status_preferring_punctuation,
)
from app.spotty_bunny_tap_health import (
    EVENT_PERSIST_INTERVAL_S,
    HID_ACTIVE_WITHIN_S,
    SECURE_INPUT_POLL_INTERVAL_S,
    TAP_HEALTH_CHECK_INTERVAL_S,
    TAP_SILENT_AFTER_S,
    TAP_STATE_DISABLED,
    TAP_STATE_MISSING,
    TAP_STATE_OK,
    TAP_STATE_REINSTALLING,
    TAP_STATE_SILENT,
    SpottyBunnyHealth,
    decide_tap_health_check,
    keyboard_idle_seconds,
    process_reinstall_failure,
    read_spotty_bunny_health,
    reset_reinstall_failures,
    secure_event_input_enabled,
    tap_silent_problem,
    try_write_spotty_bunny_health,
)
from app.spotty_bunny_update import (
    UpdateStatus,
    badge_should_show,
    cache_is_stale,
    read_cached_update_status,
    refresh_update_status,
    summarize_update_check,
)
from app.url_handler_app import (
    DEFAULT_RESTORED_MESSAGE,
    MANUAL_DEFAULT_HINT,
    app_environment,
    handler_app_path,
    handler_status,
    release_default_browser,
)
from app.version import get_build_info

FIELD_CORNER_RADIUS = 8.0
FIELD_HEIGHT = 56.0
FIELD_PLACEHOLDER = "Type a shortcut (e.g., gh, c, yt, docs). Tab is your friend :)"
FIELD_TEXT_INSET = 12.0
LOGO_GAP = 8.0
LOGO_SIZE = 40.0
PANEL_CORNER_RADIUS = 10.0
PANEL_FILL_RGB = (0.36, 0.55, 0.84)
PANEL_FRAME_RGB = (0.10, 0.28, 0.56)
PANEL_HEIGHT = 76.0
PANEL_INSET = 10.0
PANEL_WIDTH = 640.0
STATUS_COMMAND_FONT = "Courier"
STATUS_ERROR_RGB = (1.0, 0.76, 0.52)
STATUS_FONT_SIZE = 16.0
STATUS_INSET = 8.0
TABLE_HEIGHT = 140.0
TABLE_KEY_WIDTH = 160.0
TABLE_META_WIDTH = 400.0
TABLE_SEARCH_WIDTH = TABLE_KEY_WIDTH + TABLE_META_WIDTH
FIELD_LEFT = PANEL_INSET
LOGO_LEFT = PANEL_WIDTH - FIELD_LEFT - LOGO_SIZE
FIELD_WIDTH = LOGO_LEFT - FIELD_LEFT - LOGO_GAP
STATUS_WRAP_WIDTH = PANEL_WIDTH - 2.0 * PANEL_INSET

logger = logging.getLogger(__name__)

_FAILED_TAP_STATES = frozenset(
    {TAP_STATE_DISABLED, TAP_STATE_MISSING, TAP_STATE_REINSTALLING}
)
_grant_keepalive_blocked_logged = False
_last_runtime_grant: RuntimeGrant | None = None


class SpottyBunnyController(NSObject):
    """Owns the floating search panel and toggles it from the Control chord."""

    def completeWithTab_(self, _sender) -> None:
        """Run Tab completion (field editor or panel key-view)."""
        self._request_completions()

    def controlTextDidBeginEditing_(self, _notification) -> None:
        self._paint_search_editor()

    def controlTextDidChange_(self, _notification) -> None:
        if self._applying_completion:
            return
        text = str(self.field.stringValue()) if self.field is not None else ""
        if self._history_search.active:
            self._on_history_search_text_changed(text)
            return
        if self.status is not None and str(self.status.stringValue()):
            self._set_status("")
        if not self._completion_rows:
            return
        if any(
            apply_completion(self._completion_prefix, row) == text
            for row in self._completion_rows
        ):
            return
        self._hide_completions()

    def control_textView_doCommandBySelector_(self, _control, text_view, selector):
        """Tab completions, history up/down, Home/End, dismiss on Esc/Return."""
        name = field_editor_selector_name(selector)
        if self._history_search.active:
            if is_tab_completion_selector(name):
                self._accept_history_search(submit=False)
                return True
            if is_line_navigation_selector(name):
                self._apply_line_navigation(text_view, name)
                return True
            if is_completion_navigation_selector(name):
                self._move_history_search(name)
                return True
            if name in {"cancel:", "cancelOperation:"}:
                self.dismissWithEscape_(None)
                return True
            if name == "insertNewline:":
                self._accept_history_search(submit=True)
                return True
            return False
        if is_tab_completion_selector(name):
            self.completeWithTab_(None)
            return True
        if is_line_navigation_selector(name):
            self._apply_line_navigation(text_view, name)
            return True
        disposition = completion_navigation_disposition(
            name,
            has_rows=bool(self._completion_rows),
            table_visible=self._completion_table_visible(),
        )
        if disposition == "move":
            self._move_completion(name)
            return True
        if disposition == "consume":
            return True
        if disposition == "ignore":
            return False
        current = ""
        if self.field is not None:
            current = str(self.field.stringValue())
        history_text = apply_history_selector(self._history, current, name)
        if history_text is not None:
            logger.debug("history %s → %r", name, history_text)
            if self.field is not None:
                self.field.setStringValue_(history_text)
            return True
        if name in {"cancel:", "cancelOperation:"}:
            self.dismissWithEscape_(None)
            return True
        if name == "insertNewline:":
            self._submit_query()
            return True
        logger.debug("field-editor command ignored: %s", name)
        return False

    def checkEventTapHealth_(self, _timer) -> None:
        """Periodic timer: re-enable or reinstall a stale CGEventTap."""
        _check_event_tap_health(self)

    def checkDefaultBrowser_(self, _timer) -> None:
        """One-shot timer after launch: check the default web browser now."""
        _check_default_browser()

    def pollDefaultBrowser_(self, _timer) -> None:
        """Hourly tick: check the default web browser when a day has passed."""
        _check_default_browser(only_if_due=True)

    def persistTapActivity_(self, _timer) -> None:
        """Write the latest tap timestamps outside the event-tap callback."""
        _persist_tap_activity(self, chord=False)

    def pollSecureInput_(self, _timer) -> None:
        """Record Secure Input so a short password prompt is not missed."""
        _note_hid_activity(self)
        _note_secure_input(self)

    def checkForUpdates_(self, _sender) -> None:
        """Force an immediate PyPI/server check, bypassing the daily cache.

        If a check is already in flight, queue this one instead of dropping
        it silently — it runs (forced, with a result reported) as soon as
        the in-flight one finishes.
        """
        logger.info("check for updates from logo menu")
        self._set_status(CHECK_FOR_UPDATES_STATUS)
        self._schedule_update_check(force=True, announce=True)

    def dismissWithEscape_(self, _sender) -> None:
        """Hide About first, then the overlay. Ignore repeats until key-up."""
        if self._escape_held:
            return
        self._escape_held = True
        if not self.visible:
            return
        if self._about_open:
            self.hideAbout_(None)
            return
        if self._history_search.active:
            logger.info("escape → cancel history search")
            self._cancel_history_search()
            return
        logger.info("escape → hide")
        self.hide()

    def hide(self) -> None:
        logger.info("hide panel (was visible=%s)", self.visible)
        self._resolve_seq += 1
        self._resolving = False
        self._exit_history_search()
        self._hide_about_panel()
        self._hide_completions()
        self._set_status("")
        panel = getattr(self, "panel", None)
        if panel is not None:
            panel.orderOut_(None)
        self._became_key = False
        self.visible = False

    def hideAbout_(self, _sender) -> None:
        """Dismiss the about card without hiding the search overlay."""
        self._hide_about_panel()
        if self.visible and self.panel is not None:
            self.panel.makeKeyAndOrderFront_(None)
            if self.field is not None:
                self.panel.makeFirstResponder_(self.field)
                self._paint_search_editor()

    def init(self):
        self = objc.super(SpottyBunnyController, self).init()
        if self is None:
            return None
        self._about_panel = None
        self._about_open = False
        self._applying_completion = False
        self._awaiting_tap_event = False
        self._became_key = False
        self._base_url = ""
        self._completer = None
        self._completion_prefix = ""
        self._completion_rows: list[CompletionRow] = []
        self._completion_seq = 0
        self._entries: list = []
        self._escape_held = False
        self._history = HistoryNavigator()
        self._history_search = HistorySearchSession()
        self._io = ThreadIo()
        self._last_chord_at: float | None = None
        self._last_chord_persisted_at = 0.0
        self._last_hid_active_at: float | None = None
        self._last_secure_input_at: float | None = None
        self._last_tap_event_at: float | None = None
        self._last_tap_event_persisted_at = 0.0
        self._last_tap_persist_attempt_at = 0.0
        self._logo_menu = None
        self._resolve_seq = 0
        self._resolving = False
        self._secure_input_timer = None
        self._self_stale = False
        self._server_skewed = False
        self._shortcuts_load_failed = False
        self._silent_tap_streak = 0
        self._update_check_pending = False
        self._update_check_requeue = False
        self._update_status = read_cached_update_status()
        self.callback = None
        self.chord = ChordTracker()
        self.chord_keys = CONTROL_CHORD_KEYS
        self.hotkey_choice = "auto"
        self.field = None
        self.logo = None
        self.panel = None
        self.scroll = None
        self.source = None
        self.status = None
        self.table = None
        self.tap = None
        self._tap_health_timer = None
        self._tap_started_at: float | None = None
        self.visible = False
        self._build_panel()
        self._apply_update_status()
        self._io.submit(get_build_info, lambda _result: None)
        self._schedule_update_check()
        return self

    def installSpottyBunny_(self, _sender) -> None:
        """Install the login LaunchAgent, then quit so launchd owns the overlay."""
        logger.info("install from logo menu")
        self._set_status(INSTALL_STATUS)
        self._io.submit(self._perform_install, self._install_ready)

    def menuNeedsUpdate_(self, menu) -> None:
        self._rebuild_logo_menu(menu)

    def numberOfRowsInTableView_(self, _table) -> int:
        return len(self._completion_rows)

    def quitSpottyBunny_(self, _sender) -> None:
        """Stop this process; boot out the LaunchAgent so KeepAlive cannot respawn."""
        logger.info("quit from logo menu")
        bootout_loaded_agent()
        quit_ns_app(ns_app=NSApp, post_wake=_post_wake_event)

    def releaseEscape_(self, _sender) -> None:
        """Arm the next Esc after the key-up of a tap or field-editor dismiss."""
        self._escape_held = False

    def showAbout_(self, _sender) -> None:
        self._toggle_about_panel()

    def show(self) -> None:
        self._escape_held = False
        self._exit_history_search()
        self._history = HistoryNavigator(load_history_lines())
        self._hide_about_panel()
        self._hide_completions()
        self._set_status("")
        self._shortcuts_load_failed = False
        if self.field is not None:
            self.field.setStringValue_("")
        self._center_panel()
        self._became_key = False
        self.visible = True
        logger.info("show panel")
        if self.panel is not None:
            # Accessory apps stay inactive; orderFrontRegardless still maps the
            # panel. Nonactivating style lets it become key without a dock bounce.
            self.panel.orderFrontRegardless()
            self.panel.makeKeyAndOrderFront_(None)
        if self.panel is not None and self.field is not None:
            self.panel.makeFirstResponder_(self.field)
            self._paint_search_editor()
        self._io.submit(self._load_completer, self._completer_loaded)
        if cache_is_stale(self._update_status.checked_at):
            self._schedule_update_check()

    def startHistorySearch_(self, _sender) -> None:
        """Enter ``Ctrl-R`` history search, or cycle to the next match."""
        if not self.visible or self._resolving:
            return
        if self._about_open:
            self.hideAbout_(None)
        if self._history_search.active:
            if self._history_search.matches:
                self._history_search.cycle_next()
                self._sync_history_search_selection()
            return
        draft = str(self.field.stringValue()) if self.field is not None else ""
        self._hide_completions()
        seq, needs_async = self._history_search.start(
            self._history.lines,
            draft=draft,
        )
        logger.info("history search start (seeded=%s)", bool(draft))
        if needs_async:
            self._apply_history_search_columns(True)
            self._set_status(HISTORY_SEARCH_STATUS)
            self._submit_history_search(seq, draft)
            return
        self._render_history_search()

    def tableViewSelectionDidChange_(self, _notification) -> None:
        """Keep history-search selection in sync when a row is clicked."""
        if not self._history_search.active or self.table is None:
            return
        idx = int(self.table.selectedRow())
        if 0 <= idx < len(self._history_search.matches):
            self._history_search.selected_index = idx

    def tableView_objectValueForTableColumn_row_(self, _table, column, row: int):
        if row < 0 or row >= len(self._completion_rows):
            return ""
        item = self._completion_rows[row]
        ident = str(column.identifier())
        if ident == "key":
            return item.insert
        if ident == "meta":
            return item.meta
        return ""

    def toggle(self) -> None:
        logger.info("toggle (visible=%s)", self.visible)
        if self.visible:
            self.hide()
        else:
            self.show()

    def uninstallSpottyBunny_(self, _sender) -> None:
        """Confirm, remove the LaunchAgent, and quit this process."""
        if not _confirm_uninstall():
            return
        logger.info("uninstall from logo menu")
        # Stage one, off the main thread: handing the default browser back can
        # wait on macOS's own confirmation prompt. It runs before the agent is
        # torn down so that guidance can still be shown to the person.
        self._io.submit(self._release_default_for_uninstall, self._default_released)

    def _release_default_for_uninstall(self) -> str | None:
        if not handler_app_path().exists():
            return None
        return release_default_browser(say=lambda text: logger.info("%s", text))

    def _default_released(self, result: object) -> None:
        def apply() -> None:
            message: str | None
            if isinstance(result, Exception):
                message = (
                    f"Could not restore the default web browser ({result}). "
                    f"{MANUAL_DEFAULT_HINT}."
                )
            else:
                message = result if isinstance(result, str) else None
            if message:
                logger.info("%s", message)
                if message != DEFAULT_RESTORED_MESSAGE:
                    _show_notice(UNINSTALL_MENU_TITLE, message)
            # Stage two: remove the agent and the app, then quit.
            self._io.submit(self._perform_uninstall, self._uninstall_ready)

        _run_on_main(apply)

    def _perform_uninstall(self) -> None:
        code = uninstall_agent(
            link_release=lambda: None,  # already handled in stage one
            print_err=lambda message: logger.info("%s", message),
        )
        if code != 0:
            raise RuntimeError(f"uninstall exited {code}")

    def upgradeSpottyBunny_(self, _sender) -> None:
        """Upgrade via pipx, rewrite the plist, then quit so KeepAlive relaunches."""
        logger.info("upgrade from logo menu")
        self._set_status(UPGRADE_STATUS)
        self._io.submit(self._perform_upgrade, self._upgrade_ready)

    def windowDidBecomeKey_(self, _notification) -> None:
        logger.debug("windowDidBecomeKey")
        self._became_key = True
        self._paint_search_editor()

    def windowDidResignKey_(self, notification) -> None:
        # Accessory + Terminal: resign fires before the panel ever becomes key.
        # Only dismiss after a successful key cycle (click-away / app switch).
        # Keep the overlay up while About is open (link clicks activate the
        # browser and would otherwise hide everything).
        logger.debug("windowDidResignKey became_key=%s", self._became_key)
        if not self.visible:
            return
        if self._about_open:
            return
        resigning = notification.object()
        if resigning is self.panel and self._became_key:
            self.hide()

    def workspaceDidWake_(self, _notification) -> None:
        """Reinstall the event tap after sleep/wake."""
        logger.info("system wake; reinstalling event tap")
        _reinstall_event_tap(self, count_failure=False)

    def _accept_history_search(self, *, submit: bool) -> None:
        selected = self._history_search.accept()
        if selected is None:
            return
        self._apply_history_search_columns(False)
        self._hide_completions()
        self._set_status("")
        self._set_field_text(selected)
        if submit:
            self._submit_query()

    def _apply_history_search_columns(self, active: bool) -> None:
        if self.table is None:
            return
        key_col = self.table.tableColumnWithIdentifier_("key")
        meta_col = self.table.tableColumnWithIdentifier_("meta")
        if key_col is not None:
            key_col.setWidth_(TABLE_SEARCH_WIDTH if active else TABLE_KEY_WIDTH)
        if meta_col is not None:
            meta_col.setHidden_(active)

    def _apply_line_navigation(self, text_view, selector: str) -> None:
        """Move or extend the caret for Home/End (and Cocoa document aliases)."""
        length = int(text_view.string().length())
        selected = text_view.selectedRange()
        location, sel_length = line_navigation_selected_range(
            text_length=length,
            selected_location=int(selected.location),
            selected_length=int(selected.length),
            to_start=is_line_start_selector(selector),
            modify=line_navigation_modifies_selection(selector),
            affinity_upstream=(
                int(text_view.selectionAffinity()) == int(NSSelectionAffinityUpstream)
            ),
        )
        text_view.setSelectedRange_(NSMakeRange(location, sel_length))

    def _outdated_badge(self) -> bool:
        """PyPI is newer, this process is stale, or the server build skews.

        ``self._self_stale`` / ``self._server_skewed`` are refreshed on the
        background daily/manual-check cadence (see ``_check_update_and_skew``)
        rather than computed here: ``spotty_self_stale()`` can re-exec a file
        and spawn a ``git`` subprocess, and this is called synchronously from
        the AppKit main thread (``menuNeedsUpdate_`` on every right-click).
        """
        return badge_should_show(
            self._update_status,
            self_stale=self._self_stale,
            server_skewed=self._server_skewed,
        )

    def _apply_update_status(self) -> None:
        outdated = self._outdated_badge()
        if self.logo is not None:
            self.logo.setImage_(make_spotty_bunny_icon(LOGO_SIZE, outdated=outdated))
        if self._logo_menu is not None:
            self._rebuild_logo_menu(self._logo_menu)
        if self._about_open:
            self._present_about_panel()

    def _build_panel(self) -> None:
        style = NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
        panel = SpottyBunnyPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0.0, 0.0, PANEL_WIDTH, PANEL_HEIGHT),
            style,
            NSBackingStoreBuffered,
            False,
        )
        panel.setLevel_(NSFloatingWindowLevel)
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        panel.setFloatingPanel_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setBecomesKeyOnlyIfNeeded_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setDelegate_(self)

        chrome = NSView.alloc().initWithFrame_(panel.contentView().bounds())
        chrome.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        apply_spotty_chrome(
            chrome,
            corner_radius=PANEL_CORNER_RADIUS,
            fill_rgb=PANEL_FILL_RGB,
            frame_rgb=PANEL_FRAME_RGB,
        )
        panel.setContentView_(chrome)

        logo = SpottyBunnyLogoButton.alloc().initWithFrame_(
            NSMakeRect(
                LOGO_LEFT,
                PANEL_INSET + (FIELD_HEIGHT - LOGO_SIZE) / 2.0,
                LOGO_SIZE,
                LOGO_SIZE,
            )
        )
        logo.setBezelStyle_(NSBezelStyleShadowlessSquare)
        logo.setBordered_(False)
        logo.setImage_(
            make_spotty_bunny_icon(LOGO_SIZE, outdated=self._outdated_badge())
        )
        logo.setImageScaling_(NSImageScaleProportionallyUpOrDown)
        logo.setTarget_(self)
        logo.setAction_("showAbout:")
        logo.setRefusesFirstResponder_(True)
        menu = NSMenu.alloc().initWithTitle_("")
        menu.setDelegate_(self)
        self._logo_menu = menu
        self._rebuild_logo_menu(menu)
        logo.setMenu_(menu)
        panel.contentView().addSubview_(logo)

        field = SpottyBunnySearchField.alloc().initWithFrame_(
            NSMakeRect(FIELD_LEFT, PANEL_INSET, FIELD_WIDTH, FIELD_HEIGHT)
        )
        cell = _CenteredFieldCell.alloc().initTextCell_("")
        cell.setEditable_(True)
        cell.setSelectable_(True)
        cell.setScrollable_(True)
        cell.setWraps_(False)
        cell.setBezeled_(False)
        cell.setBordered_(False)
        cell.setDrawsBackground_(True)
        cell.setBackgroundColor_(NSColor.blackColor())
        cell.setTextColor_(NSColor.whiteColor())
        cell.setAlignment_(NSTextAlignmentLeft)
        field.setCell_(cell)
        field.setEditable_(True)
        field.setSelectable_(True)
        field.setBezeled_(False)
        field.setBordered_(False)
        field.setFocusRingType_(NSFocusRingTypeNone)
        field.setAlignment_(NSTextAlignmentLeft)
        field.setFont_(NSFont.systemFontOfSize_(20.0))
        placeholder_style = NSMutableParagraphStyle.alloc().init()
        placeholder_style.setAlignment_(NSTextAlignmentLeft)
        field.setPlaceholderAttributedString_(
            NSAttributedString.alloc().initWithString_attributes_(
                FIELD_PLACEHOLDER,
                {
                    NSFontAttributeName: NSFont.systemFontOfSize_(20.0),
                    NSParagraphStyleAttributeName: placeholder_style,
                    "NSColor": NSColor.colorWithWhite_alpha_(0.55, 1.0),
                },
            )
        )
        field.setDrawsBackground_(True)
        field.setBackgroundColor_(NSColor.blackColor())
        field.setTextColor_(NSColor.whiteColor())
        field.setWantsLayer_(True)
        field.layer().setCornerRadius_(FIELD_CORNER_RADIUS)
        field.layer().setMasksToBounds_(True)
        field.layer().setBackgroundColor_(NSColor.blackColor().CGColor())
        field.setDelegate_(self)
        field.setRefusesFirstResponder_(False)
        panel.contentView().addSubview_(field)

        status = NSTextField.alloc().initWithFrame_(
            NSMakeRect(PANEL_INSET, PANEL_INSET, STATUS_WRAP_WIDTH, STATUS_FONT_SIZE)
        )
        status_cell = _CenteredWrappingFieldCell.alloc().initTextCell_("")
        status_cell.setEditable_(False)
        status_cell.setSelectable_(False)
        status_cell.setScrollable_(False)
        status_cell.setWraps_(True)
        status.setCell_(status_cell)
        status.setEditable_(False)
        status.setSelectable_(False)
        status.setBezeled_(False)
        status.setDrawsBackground_(False)
        status.setHidden_(True)
        status.setUsesSingleLineMode_(False)
        status.setLineBreakMode_(NSLineBreakByWordWrapping)
        status.setAlignment_(NSTextAlignmentCenter)
        status.setFont_(NSFont.systemFontOfSize_(STATUS_FONT_SIZE))
        status.setStringValue_("")
        panel.contentView().addSubview_(status)

        scroll = NSScrollView.alloc().initWithFrame_(
            NSMakeRect(
                PANEL_INSET,
                PANEL_INSET,
                PANEL_WIDTH - 2.0 * PANEL_INSET,
                TABLE_HEIGHT - 8.0,
            )
        )
        scroll.setHasVerticalScroller_(True)
        scroll.setHidden_(True)
        table = NSTableView.alloc().init()
        key_col = NSTableColumn.alloc().initWithIdentifier_("key")
        key_col.setTitle_("Shortcut")
        key_col.setWidth_(TABLE_KEY_WIDTH)
        meta_col = NSTableColumn.alloc().initWithIdentifier_("meta")
        meta_col.setTitle_("Description")
        meta_col.setWidth_(TABLE_META_WIDTH)
        table.addTableColumn_(key_col)
        table.addTableColumn_(meta_col)
        table.setDataSource_(self)
        table.setDelegate_(self)
        table.setHeaderView_(None)
        table.setRefusesFirstResponder_(True)
        scroll.setDocumentView_(table)
        panel.contentView().addSubview_(scroll)

        self.field = field
        self.logo = logo
        self.panel = panel
        self.scroll = scroll
        self.status = status
        self.table = table

    def _center_panel(self) -> None:
        if self.panel is None:
            return
        screen = _primary_screen()
        if screen is None:
            return
        visible = screen.visibleFrame()
        frame = self.panel.frame()
        frame.origin.x = (
            visible.origin.x + (visible.size.width - frame.size.width) / 2.0
        )
        frame.origin.y = (
            visible.origin.y + (visible.size.height - frame.size.height) * 0.55
        )
        self.panel.setFrame_display_(frame, True)
        if self._about_panel is not None and self._about_panel.isVisible():
            position_about_panel(self._about_panel, anchor_frame=frame)

    def _completer_loaded(self, result: object) -> None:
        def apply() -> None:
            if isinstance(result, Exception):
                logger.warning("could not load shortcuts: %s", result)
                self._shortcuts_load_failed = True
                if not self._history_search.active:
                    self._set_status(format_spotty_bunny_status(result))
                return
            completer, base_url, entries = result  # type: ignore[misc]
            self._completer = completer
            self._base_url = base_url
            self._entries = entries
            self._shortcuts_load_failed = False
            if not self._history_search.active:
                self._set_status("")
            logger.info("shortcut completer ready")
            if not self._history_search.active:
                self._maybe_offer_gh_install()

        _run_on_main(apply)

    def _completion_table_visible(self) -> bool:
        return self.scroll is not None and not self.scroll.isHidden()

    def _completions_ready(self, result: object, *, seq: int) -> None:
        def apply() -> None:
            field = str(self.field.stringValue()) if self.field is not None else ""
            if not completion_still_current(
                expected_seq=seq,
                field=field,
                prefix=self._completion_prefix,
                seq=self._completion_seq,
            ):
                return
            if not self.visible or self._history_search.active:
                return
            if isinstance(result, Exception):
                logger.warning("completion failed: %s", result)
                return
            rows, blocked_message = result  # type: ignore[misc]
            self._show_completions(rows, blocked_message=blocked_message)

        _run_on_main(apply)

    def _gh_install_ready(self, result: object) -> None:
        def apply() -> None:
            if isinstance(result, Exception):
                logger.warning("gh install failed: %s", result)
                self._set_status(format_spotty_bunny_status(result))
                return
            if result:
                self._set_status("gh installed — run: gh auth login")
                return
            self._set_status(gh_install_guidance())

        _run_on_main(apply)

    def _cancel_history_search(self) -> None:
        draft = self._history_search.cancel()
        self._apply_history_search_columns(False)
        self._hide_completions()
        self._set_status("")
        self._set_field_text(draft)

    def _exit_history_search(self) -> None:
        if not self._history_search.active:
            return
        self._history_search.reset()
        self._apply_history_search_columns(False)

    def _history_search_ready(self, result: object, *, seq: int, query: str) -> None:
        def apply() -> None:
            if not self.visible:
                return
            if isinstance(result, Exception):
                logger.warning("history search failed: %s", result)
                return
            if isinstance(result, list) and self._history_search.apply_results(
                seq, query, result
            ):
                self._render_history_search()

        _run_on_main(apply)

    def _move_history_search(self, selector: str) -> None:
        if not self._history_search.matches:
            return
        self._history_search.move(selector)
        self._sync_history_search_selection()

    def _on_history_search_text_changed(self, text: str) -> None:
        seq, needs_async = self._history_search.update_query(text)
        if needs_async:
            self._hide_completions()
            self._set_status(HISTORY_SEARCH_STATUS)
            self._submit_history_search(seq, text)
            return
        self._render_history_search()

    def _render_history_search(self) -> None:
        rows = self._history_search.rows()
        self._completion_rows = rows
        self._completion_prefix = self._history_search.query
        self._apply_history_search_columns(True)
        if self.table is not None:
            self.table.reloadData()
        self._set_status(self._history_search.status_text())
        self._set_table_visible(bool(rows))
        if rows:
            self._sync_history_search_selection()

    def _submit_history_search(self, seq: int, query: str) -> None:
        candidates = self._history_search.candidates
        self._io.submit(
            lambda: filter_candidates(candidates, query),
            lambda result: self._history_search_ready(result, seq=seq, query=query),
        )

    def _sync_history_search_selection(self) -> None:
        if self.table is None or not self._history_search.matches:
            return
        idx = self._history_search.selected_index
        self.table.selectRowIndexes_byExtendingSelection_(
            NSIndexSet.indexSetWithIndex_(idx),
            False,
        )
        self.table.scrollRowToVisible_(idx)

    def _hide_about_panel(self) -> None:
        if self._about_panel is not None:
            self._about_panel.orderOut_(None)
        self._about_open = False

    def _toggle_about_panel(self) -> None:
        if self._about_open:
            self.hideAbout_(None)
            return
        self._present_about_panel()

    def _hide_completions(self) -> None:
        self._completion_seq += 1
        self._completion_prefix = ""
        self._completion_rows = []
        if self.table is not None:
            self.table.reloadData()
        self._set_table_visible(False)

    def _install_ready(self, result: object) -> None:
        def apply() -> None:
            if isinstance(result, Exception):
                logger.warning("install failed: %s", result)
                self._set_status(format_spotty_bunny_status(result))
                return
            logger.info("install finished; quitting for LaunchAgent")
            quit_ns_app(ns_app=NSApp, post_wake=_post_wake_event)

        _run_on_main(apply)

    def _layout_search_chrome(
        self, *, table_visible: bool, status_message: str | None = None
    ) -> None:
        status_band = self._status_band_height(status_message)
        table = TABLE_HEIGHT if table_visible else 0.0
        origin_y = PANEL_INSET + table + status_band
        if self.field is not None:
            self.field.setFrame_(
                NSMakeRect(FIELD_LEFT, origin_y, FIELD_WIDTH, FIELD_HEIGHT)
            )
        if self.logo is not None:
            self.logo.setFrame_(
                NSMakeRect(
                    LOGO_LEFT,
                    origin_y + (FIELD_HEIGHT - LOGO_SIZE) / 2.0,
                    LOGO_SIZE,
                    LOGO_SIZE,
                )
            )
        if self.status is not None:
            has_status = status_band > 0.0
            self.status.setHidden_(not has_status)
            if has_status:
                if table_visible:
                    origin_status = PANEL_INSET + table
                    status_height = status_band
                else:
                    origin_status = 0.0
                    status_height = origin_y
                self.status.setFrame_(
                    NSMakeRect(
                        PANEL_INSET, origin_status, STATUS_WRAP_WIDTH, status_height
                    )
                )

    def _load_completer(self) -> object:
        base_url = resolve_base_url(persist=False, allow_prompt=False)
        entries = fetch_key_entries(base_url=base_url)
        if entries_need_github_completion(entries):
            token = resolve_github_token()
            if token:
                bootstrap_github_completion_cache(
                    url_templates=[entry.url for entry in entries],
                    token=token,
                )
            else:
                warn_github_completion(
                    "github-startup-unavailable",
                    "GitHub Tab completion unavailable at startup: %s",
                    github_completion_unavailable_message(),
                )
        completer = make_spotty_completer(
            entries=entries,
            suggestions_fn=lambda query: fetch_suggestions(query, base_url=base_url),
        )
        return completer, base_url, entries

    def _maybe_offer_gh_install(self) -> None:
        """Surface missing ``gh``; admins with Homebrew may install in-place."""
        if not entries_need_github_completion(self._entries):
            return
        if github_token_from_environ() or gh_is_available():
            return
        guidance = gh_install_guidance()
        if can_offer_gh_install() and _confirm_install_gh():
            self._set_status("Installing gh via Homebrew…")
            self._io.submit(install_gh_via_homebrew, self._gh_install_ready)
            return
        self._set_status(guidance)

    def _move_completion(self, selector: str) -> None:
        if (
            not self._completion_rows
            or not self._completion_table_visible()
            or self.table is None
            or self.field is None
        ):
            return
        idx = completion_row_after_selector(
            int(self.table.selectedRow()),
            row_count=len(self._completion_rows),
            selector=selector,
        )
        self.table.selectRowIndexes_byExtendingSelection_(
            NSIndexSet.indexSetWithIndex_(idx),
            False,
        )
        self.table.scrollRowToVisible_(idx)
        if completion_browse_all(self._completion_prefix):
            return
        row = self._completion_rows[idx]
        self._set_field_text(apply_completion(self._completion_prefix, row))

    def _paint_search_editor(self) -> None:
        if self.field is None:
            return
        editor = self.field.currentEditor()
        if editor is None:
            return
        inner = self.field.cell().drawingRectForBounds_(self.field.bounds())
        editor.setFrame_(inner)
        editor.setDrawsBackground_(False)
        editor.setBackgroundColor_(NSColor.blackColor())
        editor.setTextColor_(NSColor.whiteColor())
        editor.setInsertionPointColor_(NSColor.whiteColor())
        editor.setAlignment_(NSTextAlignmentLeft)
        editor.setFont_(self.field.font())
        editor.setTextContainerInset_(NSMakeSize(0.0, 0.0))
        container = editor.textContainer()
        if container is not None:
            container.setLineFragmentPadding_(0.0)

    def _perform_install(self) -> None:
        if install_agent(skip_chord_confirm=True) != 0:
            raise RuntimeError("LaunchAgent install failed")

    def _perform_upgrade(self) -> None:
        from app.cli import run_upgrade

        # Bounce only the server agent here; bouncing Spotty from inside the
        # overlay would kill this process mid-upgrade. Plist refresh + quit
        # lets launchd relaunch Spotty with the new binary.
        run_upgrade(
            print_fn=lambda message: logger.info("%s", message),
            refresh_launch_agents="server",
        )
        if refresh_agent_plist() != 0:
            raise RuntimeError("LaunchAgent plist refresh failed")

    def _present_about_panel(self) -> None:
        if self._about_panel is not None:
            self._about_panel.setDelegate_(None)
            self._about_panel.orderOut_(None)
            self._about_panel.close()
            self._about_panel = None
        self._about_panel = build_about_panel(update=self._update_status)
        self._about_panel.setDelegate_(self)
        if self.panel is not None:
            position_about_panel(self._about_panel, anchor_frame=self.panel.frame())
        self._about_open = True
        self._about_panel.orderFrontRegardless()
        self._about_panel.makeKeyAndOrderFront_(None)

    def _rebuild_logo_menu(self, menu) -> None:
        menu.removeAllItems()
        for title, action in logo_menu_specs(
            installed=is_agent_installed(),
            outdated=self._outdated_badge(),
        ):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title,
                action,
                "",
            )
            item.setTarget_(self)
            menu.addItem_(item)

    def _request_completions(self) -> None:
        if self._completer is None or self.field is None:
            logger.warning("tab ignored (completer not ready)")
            if self._completer is None and self._shortcuts_load_failed:
                self._set_status(SHORTCUTS_LOAD_FAILED)
            return
        text = str(self.field.stringValue())
        logger.info("tab complete %r", text)
        self._completion_rows = []
        if self.table is not None:
            self.table.reloadData()
        self._set_table_visible(False)
        self._completion_prefix = text
        self._completion_seq += 1
        seq = self._completion_seq
        completer = self._completer
        entries = list(self._entries)

        def fetch() -> object:
            rows = completions_for(text, completer)
            blocked: str | None = None
            if not rows:
                # Resolve token off the AppKit thread (gh auth token / keychain).
                blocked = github_param_completion_blocked_message(text, entries)
            return rows, blocked

        self._io.submit(
            fetch,
            lambda result: self._completions_ready(result, seq=seq),
        )

    def _resolve_ready(self, result: object, *, seq: int) -> None:
        def apply() -> None:
            if not resolve_still_current(expected_seq=seq, seq=self._resolve_seq):
                return
            self._resolving = False
            if isinstance(result, Exception):
                logger.warning("resolve failed: %s", result)
                if not self._history_search.active:
                    self._hide_completions()
                    self._set_status(format_spotty_bunny_status(result))
                return
            logger.info("opened %s", result)
            self.hide()

        _run_on_main(apply)

    def _set_field_text(self, text: str) -> None:
        if self.field is None:
            return
        self._applying_completion = True
        self.field.setStringValue_(text)
        editor = self.field.currentEditor()
        if editor is not None:
            editor.setString_(text)
            editor.setSelectedRange_(NSMakeRange(len(text), 0))

        def clear_flag() -> None:
            self._applying_completion = False

        # Deferred so a delayed controlTextDidChange_ still sees the flag and
        # does not immediately hide the completion table we just showed.
        NSOperationQueue.mainQueue().addOperationWithBlock_(clear_flag)

    def _set_status(self, message: str) -> None:
        if self.status is None:
            return
        if message:
            self.status.setAttributedStringValue_(
                self._status_attributed(message, color=self._status_error_color())
            )
        else:
            self.status.setStringValue_("")
        table_visible = self.scroll is not None and not self.scroll.isHidden()
        if self.panel is not None:
            frame = self.panel.frame()
            frame.size.height = (
                PANEL_HEIGHT
                + (TABLE_HEIGHT if table_visible else 0.0)
                + self._status_band_height(message)
            )
            self.panel.setFrame_display_(frame, True)
        self._layout_search_chrome(table_visible=table_visible, status_message=message)
        self._center_panel()

    def _set_table_visible(self, visible: bool) -> None:
        if self.scroll is None or self.panel is None or self.field is None:
            return
        self.scroll.setHidden_(not visible)
        frame = self.panel.frame()
        frame.size.height = (
            PANEL_HEIGHT
            + (TABLE_HEIGHT if visible else 0.0)
            + self._status_band_height()
        )
        self.panel.setFrame_display_(frame, True)
        self._layout_search_chrome(table_visible=visible)
        if visible:
            self.scroll.setFrame_(
                NSMakeRect(
                    PANEL_INSET,
                    PANEL_INSET,
                    PANEL_WIDTH - 2.0 * PANEL_INSET,
                    TABLE_HEIGHT - 8.0,
                )
            )
        self._center_panel()

    def _schedule_update_check(
        self, *, force: bool = False, announce: bool = False
    ) -> None:
        if self._update_check_pending:
            # Don't drop a manual check on the floor because a background one
            # is already in flight — run it (forced, announced) right after.
            if force:
                self._update_check_requeue = True
            return
        self._update_check_pending = True
        self._io.submit(
            partial(_check_update_and_skew, force=force),
            lambda result: self._update_check_ready(result, announce=announce),
        )

    def _show_completions(
        self,
        rows: list[CompletionRow],
        *,
        blocked_message: str | None = None,
    ) -> None:
        self._completion_rows = rows
        if not rows:
            prefix = self._completion_prefix
            self._hide_completions()
            surface_blocked_github_completion(
                prefix,
                blocked_message,
                set_status=self._set_status,
            )
            return
        self._set_status("")
        if self.field is not None and should_auto_insert_completion(
            self._completion_prefix, rows
        ):
            self._set_field_text(apply_completion(self._completion_prefix, rows[0]))
        if self.table is not None:
            self.table.reloadData()
            self.table.selectRowIndexes_byExtendingSelection_(
                NSIndexSet.indexSetWithIndex_(0),
                False,
            )
            self.table.scrollRowToVisible_(0)
        self._set_table_visible(
            completion_table_should_show(self._completion_prefix, rows)
        )

    def _status_attributed(self, message: str, *, color):
        """Build wrapping, centered status copy with Courier command spans."""
        wrapped = wrap_status_preferring_punctuation(
            message, fits=self._status_line_fits
        )
        return self._status_runs_attributed(wrapped, color=color)

    def _status_band_height(self, message: str | None = None) -> float:
        text = message
        if text is None and self.status is not None:
            text = str(self.status.stringValue())
        if not text:
            return 0.0
        current = self._status_text_height(text)
        canned = max(
            (
                self._status_text_height(line)
                for line in canned_spotty_bunny_status_lines()
            ),
            default=current,
        )
        return 2.0 * STATUS_INSET + max(current, canned)

    def _status_error_color(self):
        red, green, blue = STATUS_ERROR_RGB
        return NSColor.colorWithSRGBRed_green_blue_alpha_(red, green, blue, 1.0)

    def _status_line_fits(self, text: str) -> bool:
        attributed = self._status_runs_attributed(
            text.replace("\n", " "),
            color=self._status_error_color(),
            wrap=False,
        )
        bounds = attributed.boundingRectWithSize_options_(
            NSMakeSize(10000.0, 10000.0),
            NSStringDrawingUsesLineFragmentOrigin | NSStringDrawingUsesFontLeading,
        )
        return float(math.ceil(bounds.size.width)) <= STATUS_WRAP_WIDTH

    def _status_runs_attributed(self, message: str, *, color, wrap: bool = True):
        body = NSFont.systemFontOfSize_(STATUS_FONT_SIZE)
        mono = NSFont.fontWithName_size_(STATUS_COMMAND_FONT, STATUS_FONT_SIZE)
        if mono is None:
            mono = NSFont.userFixedPitchFontOfSize_(STATUS_FONT_SIZE)
        result = NSMutableAttributedString.alloc().init()
        for text, is_command in status_text_runs(message):
            chunk = NSAttributedString.alloc().initWithString_attributes_(
                text,
                {
                    NSFontAttributeName: mono if is_command else body,
                    NSForegroundColorAttributeName: color,
                },
            )
            result.appendAttributedString_(chunk)
        if result.length() == 0:
            return result
        paragraph = NSMutableParagraphStyle.alloc().init()
        paragraph.setAlignment_(NSTextAlignmentCenter)
        if wrap:
            paragraph.setLineBreakMode_(NSLineBreakByWordWrapping)
        else:
            paragraph.setLineBreakMode_(NSLineBreakByClipping)
        result.addAttribute_value_range_(
            NSParagraphStyleAttributeName,
            paragraph,
            NSMakeRange(0, result.length()),
        )
        return result

    def _status_text_height(self, message: str) -> float:
        if not message:
            return 0.0
        attributed = self._status_attributed(message, color=self._status_error_color())
        bounds = attributed.boundingRectWithSize_options_(
            NSMakeSize(STATUS_WRAP_WIDTH, 10000.0),
            NSStringDrawingUsesLineFragmentOrigin | NSStringDrawingUsesFontLeading,
        )
        return float(math.ceil(bounds.size.height))

    def _submit_query(self) -> None:
        if self.field is None or self._resolving:
            return
        query = str(self.field.stringValue()).strip()
        if (
            not query
            and self._completion_table_visible()
            and self._completion_rows
            and self.table is not None
        ):
            idx = int(self.table.selectedRow())
            if idx < 0:
                idx = 0
            if idx < len(self._completion_rows):
                query = apply_completion(
                    self._completion_prefix, self._completion_rows[idx]
                ).strip()
                self._set_field_text(query)
        if not query:
            self.hide()
            return
        self._resolve_seq += 1
        seq = self._resolve_seq
        self._resolving = True
        self._set_status("")
        cached_base = self._base_url

        def work() -> str:
            base_url = cached_base or resolve_base_url(
                persist=False, allow_prompt=False
            )
            resolved = lookup_resolved(query, base_url=base_url)
            if not resolve_still_current(expected_seq=seq, seq=self._resolve_seq):
                return resolved.url
            open_resolved(resolved, open_fn=open_url)
            append_history_line(query)
            return resolved.url

        self._io.submit(work, lambda result: self._resolve_ready(result, seq=seq))

    def _update_check_ready(self, result: object, *, announce: bool = False) -> None:
        def apply() -> None:
            self._update_check_pending = False
            requeue = self._update_check_requeue
            self._update_check_requeue = False
            if isinstance(result, Exception):
                logger.warning("update/skew check failed: %s", result)
                if announce:
                    self._set_status("Could not check for updates.")
            elif isinstance(result, tuple) and isinstance(result[0], UpdateStatus):
                status, server_skew, self_stale = result
                server_skewed = server_skew == "server_behind"
                self._update_status = status
                self._server_skewed = server_skewed
                self._self_stale = self_stale
                self._apply_update_status()
                if announce:
                    self._set_status(
                        summarize_update_check(
                            status,
                            self_stale=self_stale,
                            server_skewed=server_skewed,
                            server_ahead=server_skew == "server_ahead",
                        )
                    )
            if requeue:
                self._set_status(CHECK_FOR_UPDATES_STATUS)
                self._schedule_update_check(force=True, announce=True)

        _run_on_main(apply)

    def _uninstall_ready(self, result: object) -> None:
        def apply() -> None:
            if isinstance(result, Exception):
                # The KeepAlive agent may still be loaded: quitting now would
                # have launchd start the overlay again, so stay up and say why.
                logger.warning("uninstall failed: %s", result)
                self._set_status(format_spotty_bunny_status(result))
                return
            quit_ns_app(ns_app=NSApp, post_wake=_post_wake_event)

        _run_on_main(apply)

    def _upgrade_ready(self, result: object) -> None:
        def apply() -> None:
            if isinstance(result, Exception):
                logger.warning("upgrade failed: %s", result)
                self._set_status(format_spotty_bunny_status(result))
                return
            logger.info("upgrade finished; quitting for relaunch")
            quit_ns_app(ns_app=NSApp, post_wake=_post_wake_event)

        _run_on_main(apply)


class SpottyBunnyLogoButton(NSButton):
    """Bunny icon: left-click About; right-click Install/Quit/Uninstall/Upgrade."""

    def rightMouseDown_(self, event) -> None:
        menu = self.menu()
        if menu is None:
            objc.super(SpottyBunnyLogoButton, self).rightMouseDown_(event)
            return
        NSMenu.popUpContextMenu_withEvent_forView_(menu, event, self)


class SpottyBunnyPanel(NSPanel):
    """Borderless floating panel that can still host a key field editor."""

    def canBecomeKeyWindow(self) -> bool:
        return True

    def cancelOperation_(self, sender) -> None:
        delegate = self.delegate()
        if delegate is not None:
            delegate.dismissWithEscape_(sender)

    def keyDown_(self, event) -> None:
        if int(event.keyCode()) == ESCAPE_KEYCODE:
            self.cancelOperation_(self)
            return
        if _dispatch_history_search_key_equivalent(event, self.delegate()):
            return
        if int(event.keyCode()) == TAB_KEYCODE:
            delegate = self.delegate()
            if delegate is not None:
                history_search = getattr(delegate, "_history_search", None)
                if history_search is not None and history_search.active:
                    delegate._accept_history_search(submit=False)
                else:
                    delegate.completeWithTab_(self)
            return
        if int(event.keyCode()) in {PAGE_DOWN_KEYCODE, PAGE_UP_KEYCODE}:
            delegate = self.delegate()
            selector = page_selector_for_keycode(int(event.keyCode()))
            if delegate is not None and selector is not None:
                history_search = getattr(delegate, "_history_search", None)
                if (
                    history_search is not None
                    and history_search.active
                    and history_search.matches
                ):
                    delegate._move_history_search(selector)
                    return
                if getattr(
                    delegate, "_completion_table_visible", lambda: False
                )() and getattr(delegate, "_completion_rows", None):
                    delegate._move_completion(selector)
                    return
        objc.super(SpottyBunnyPanel, self).keyDown_(event)

    def keyUp_(self, event) -> None:
        if int(event.keyCode()) == ESCAPE_KEYCODE:
            delegate = self.delegate()
            if delegate is not None:
                delegate.releaseEscape_(self)
            return
        objc.super(SpottyBunnyPanel, self).keyUp_(event)

    def performKeyEquivalent_(self, event) -> bool:
        if int(event.keyCode()) == ESCAPE_KEYCODE:
            self.cancelOperation_(self)
            return True
        if _dispatch_history_search_key_equivalent(event, self.delegate()):
            return True
        if _dispatch_edit_key_equivalent(event):
            return True
        return bool(objc.super(SpottyBunnyPanel, self).performKeyEquivalent_(event))


class SpottyBunnySearchField(NSTextField):
    """Search field that keeps Cut/Copy/Paste working without an Edit menu bar."""

    def performKeyEquivalent_(self, event) -> bool:
        window = self.window()
        delegate = window.delegate() if window is not None else self.delegate()
        if _dispatch_history_search_key_equivalent(event, delegate):
            return True
        if _dispatch_edit_key_equivalent(event):
            return True
        return bool(
            objc.super(SpottyBunnySearchField, self).performKeyEquivalent_(event)
        )


def _primary_screen():
    """Return the menu-bar display (screens[0]), not the keyboard-focus screen."""
    screens = NSScreen.screens()
    return screens[0] if screens else None


def _print_hotkey_banner(controller: SpottyBunnyController) -> None:
    print(
        f"spotty-bunny: hold one {controller.chord_keys.name.capitalize()}, "
        "press the other for the search box (Ctrl-C to quit)",
        file=sys.stderr,
    )


def run_spotty_bunny_app() -> int:
    """Run NSApplication until SIGINT (Ctrl-C) or NSApp.stop_."""
    NSApplication.sharedApplication()
    NSApp.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    NSApp.finishLaunching()
    _install_edit_menu()
    controller = SpottyBunnyController.alloc().init()
    logger.info("NSApplication ready (activationPolicy=accessory)")
    # Pinned choices resolve synchronously, so the banner prints immediately;
    # "auto" probes for an external keyboard off-thread (see
    # _resolve_configured_chord), so the banner is deferred until that first
    # resolution lands to avoid naming the wrong chord (e.g. printing
    # "Control" when auto is about to resolve to Option on a laptop).
    _resolve_configured_chord(
        controller, on_resolved=partial(_print_hotkey_banner, controller)
    )
    _record_runtime_grant()
    # A tap that starts disabled is not counted here: the first health check
    # tries to heal it and counts the failure if that does not work. When the
    # cause is missing TCC grants (Homebrew Python moved, etc.), log that now
    # so KeepAlive thrash is not the first signal (bunnify#686).
    prior_health = read_spotty_bunny_health()
    tap_ok = _startup_event_tap(controller)
    tap_state, awaiting = _startup_tap_publication(
        prior_health, tap_missing=controller.tap is None, tap_ok=tap_ok
    )
    controller._awaiting_tap_event = awaiting
    _publish_startup_tap_health(controller, awaiting=awaiting, tap_state=tap_state)
    reset_reinstall_failures()
    if not tap_ok:
        _note_grant_blocked_tap(failures=0, quiet=True)
    _register_wake_observer(controller)
    _schedule_tap_health_checks(controller)
    _schedule_secure_input_polls(controller)
    _schedule_tap_activity_persists(controller)
    _schedule_default_browser_checks(controller)
    logger.info("event loop starting (MachSignals SIGINT → NSApp.stop_)")
    # AppHelper.runEventLoop() skips Mach SIGINT when NSApp already exists.
    MachSignals.signal(signal.SIGINT, _quit_on_sigint)
    NSApp.run()
    # The tap callback keeps chord times in memory. Flush them on a clean exit
    # so status and doctor still see a hotkey that completed before the timer.
    _persist_tap_activity(controller, chord=False)
    logger.info("event loop exited")
    return 0


class _CenteredFieldCell(NSTextFieldCell):
    """Pad the search field; left-align and vertically center hint and caret."""

    def drawInteriorWithFrame_inView_(self, rect, view):
        objc.super(_CenteredFieldCell, self).drawInteriorWithFrame_inView_(
            self._vertically_centered_text_rect(rect),
            view,
        )

    def drawingRectForBounds_(self, rect):
        return self._vertically_centered_text_rect(rect)

    def editWithFrame_inView_editor_delegate_event_(
        self, rect, view, editor, delegate, event
    ):
        objc.super(
            _CenteredFieldCell, self
        ).editWithFrame_inView_editor_delegate_event_(
            self._vertically_centered_text_rect(rect),
            view,
            editor,
            delegate,
            event,
        )

    def selectWithFrame_inView_editor_delegate_start_length_(
        self, rect, view, editor, delegate, start, length
    ):
        objc.super(
            _CenteredFieldCell, self
        ).selectWithFrame_inView_editor_delegate_start_length_(
            self._vertically_centered_text_rect(rect),
            view,
            editor,
            delegate,
            start,
            length,
        )

    def titleRectForBounds_(self, rect):
        return self._vertically_centered_text_rect(rect)

    def _padded_rect(self, rect):
        return NSMakeRect(
            rect.origin.x + FIELD_TEXT_INSET,
            rect.origin.y + FIELD_TEXT_INSET,
            max(0.0, rect.size.width - 2.0 * FIELD_TEXT_INSET),
            max(0.0, rect.size.height - 2.0 * FIELD_TEXT_INSET),
        )

    def _text_line_height(self) -> float:
        font = self.font()
        if font is None:
            return 0.0
        return float(NSLayoutManager.alloc().init().defaultLineHeightForFont_(font))

    def _vertically_centered_text_rect(self, rect):
        padded = self._padded_rect(rect)
        text_height = self._text_line_height()
        if text_height <= 0.0 or padded.size.height <= text_height:
            return padded
        inset = (padded.size.height - text_height) / 2.0
        return NSMakeRect(
            padded.origin.x,
            padded.origin.y + inset,
            padded.size.width,
            text_height,
        )


class _CenteredWrappingFieldCell(NSTextFieldCell):
    """Wrap status copy and center the text block vertically in the cell."""

    def drawInteriorWithFrame_inView_(self, rect, view):
        attributed = self.attributedStringValue()
        if attributed is not None and int(attributed.length()) > 0:
            attributed.drawWithRect_options_(
                self._centered_title_rect(rect),
                NSStringDrawingUsesLineFragmentOrigin | NSStringDrawingUsesFontLeading,
            )
            return
        objc.super(_CenteredWrappingFieldCell, self).drawInteriorWithFrame_inView_(
            self._centered_title_rect(rect),
            view,
        )

    def titleRectForBounds_(self, rect):
        return self._centered_title_rect(
            objc.super(_CenteredWrappingFieldCell, self).titleRectForBounds_(rect)
        )

    def _centered_title_rect(self, rect):
        attributed = self.attributedStringValue()
        if attributed is None or int(attributed.length()) == 0:
            text = str(self.stringValue() or "")
            if not text:
                return rect
            font = self.font() or NSFont.systemFontOfSize_(STATUS_FONT_SIZE)
            attributed = NSAttributedString.alloc().initWithString_attributes_(
                text,
                {NSFontAttributeName: font},
            )
        bounds = attributed.boundingRectWithSize_options_(
            NSMakeSize(rect.size.width, 10000.0),
            NSStringDrawingUsesLineFragmentOrigin | NSStringDrawingUsesFontLeading,
        )
        text_height = float(math.ceil(bounds.size.height))
        if rect.size.height <= text_height:
            return rect
        inset = (rect.size.height - text_height) / 2.0
        return NSMakeRect(
            rect.origin.x,
            rect.origin.y + inset,
            rect.size.width,
            text_height,
        )


def _show_notice(title: str, text: str) -> None:
    """Tell the person something that would otherwise only reach the log."""
    alert = NSAlert.alloc().init()
    alert.setAlertStyle_(NSAlertStyleWarning)
    alert.setMessageText_(title)
    alert.setInformativeText_(text)
    alert.addButtonWithTitle_("OK")
    alert.runModal()


def _ask_default_browser_changed(handlers: Handlers) -> Choice:
    """Ask whether the person changed the default web browser on purpose."""
    title, text = question(handlers)
    alert = NSAlert.alloc().init()
    alert.setAlertStyle_(NSAlertStyleWarning)
    alert.setMessageText_(title)
    alert.setInformativeText_(text)
    for button_title, _choice in BUTTONS_IN_ORDER:
        alert.addButtonWithTitle_(button_title)
    return choice_for_button(int(alert.runModal()) - int(NSAlertFirstButtonReturn))


def _open_default_browser_settings() -> None:
    """Open System Settings; macOS asks the person to confirm the change itself."""
    try:
        subprocess.run(["/usr/bin/open", SETTINGS_URL], check=False, timeout=10)
    except OSError, subprocess.SubprocessError:
        logger.warning("could not open System Settings", exc_info=True)


def _check_default_browser(*, only_if_due: bool = False) -> None:
    """Run one default-browser check; it must never take the overlay down."""
    try:
        handler = handler_status(check_bunnify=False)
        # The Links app reads its config with the overrides it was built with
        # (for example BUNNIFY_HOST), which this login agent does not inherit.
        environ = app_environment(handler.route_env)
        outcome = run_check(
            only_if_due=only_if_due,
            installed=handler.installed,
            environ=environ,
            ask=_ask_default_browser_changed,
            open_settings=_open_default_browser_settings,
        )
        if outcome is Outcome.ASKED_STOP_FAILED:
            _show_notice(
                "Could not save your choice",
                "Bunnify could not write config.toml, so it will keep checking the "
                "default web browser and may ask again tomorrow. To turn the check "
                "off yourself, set default_browser_check = false in config.toml.",
            )
    except Exception:
        logger.warning("default browser check failed", exc_info=True)


def _confirm_install_gh() -> bool:
    """Ask before running ``brew install gh`` from the overlay."""
    alert = NSAlert.alloc().init()
    alert.setAlertStyle_(NSAlertStyleWarning)
    alert.setMessageText_("Install GitHub CLI?")
    alert.setInformativeText_(
        "Repo Tab completion needs the GitHub CLI (gh). "
        "Install it with Homebrew now (brew install gh)?"
    )
    alert.addButtonWithTitle_("Install")
    alert.addButtonWithTitle_("Not now")
    return int(alert.runModal()) == int(NSAlertFirstButtonReturn)


def _check_update_and_skew(*, force: bool) -> tuple[UpdateStatus, ServerSkew, bool]:
    """Background-thread work for the daily/manual update check.

    Bundles the PyPI lookup with a fresh server-skew read and self-staleness
    check so a genuine client/server mismatch (the About panel's #377 case)
    and a stale-in-place-upgrade overlay can both drive the icon badge, on
    the same infrequent cadence as the PyPI check. Also keeps
    ``spotty_self_stale()`` — which can re-exec a file and spawn a ``git``
    subprocess — off the AppKit main thread, which only reads the cached
    result via ``_outdated_badge()``.
    """
    status = refresh_update_status(force=force)
    server_skew = load_about_runtime_info().server_skew
    self_stale = spotty_self_stale()
    return status, server_skew, self_stale


def _confirm_uninstall() -> bool:
    """Ask before removing the LaunchAgent. Uninstall is the first button."""
    alert = NSAlert.alloc().init()
    alert.setAlertStyle_(NSAlertStyleWarning)
    alert.setMessageText_(UNINSTALL_MENU_TITLE)
    alert.setInformativeText_(UNINSTALL_INFORMATIVE)
    alert.addButtonWithTitle_(UNINSTALL_MENU_TITLE)
    alert.addButtonWithTitle_("Cancel")
    return int(alert.runModal()) == int(NSAlertFirstButtonReturn)


def _control_key_down(keycode: int) -> bool:
    return bool(CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, keycode))


_CHORD_MODIFIER_FLAG_MASK: dict[str, int] = {
    "control": kCGEventFlagMaskControl,
    "option": kCGEventFlagMaskAlternate,
    "command": kCGEventFlagMaskCommand,
}


def _chord_modifier_flag_mask(chord_keys: ChordKeys) -> int:
    return int(_CHORD_MODIFIER_FLAG_MASK.get(chord_keys.name, kCGEventFlagMaskControl))


def _describe_event_key(keycode: int, flags: int) -> str:
    return describe_key(
        keycode,
        command=bool(flags & kCGEventFlagMaskCommand),
        control=bool(flags & kCGEventFlagMaskControl),
        fn=bool(flags & kCGEventFlagMaskSecondaryFn),
        option=bool(flags & kCGEventFlagMaskAlternate),
        shift=bool(flags & kCGEventFlagMaskShift),
    )


def _dispatch_edit_key_equivalent(event) -> bool:
    """Send Cut/Copy/Paste/Select All/Undo to the first responder when possible."""
    flags = int(event.modifierFlags()) & int(
        NSEventModifierFlagDeviceIndependentFlagsMask
    )
    command = bool(flags & int(NSEventModifierFlagCommand))
    control = bool(flags & int(NSEventModifierFlagControl))
    option = bool(flags & int(NSEventModifierFlagOption))
    shift = bool(flags & int(NSEventModifierFlagShift))
    if not edit_command_modifiers_ok(command=command, control=control, option=option):
        return False
    characters = event.charactersIgnoringModifiers() or ""
    action = edit_action_for_key(str(characters), command=True, shift=shift)
    if action is None:
        return False
    return bool(NSApp.sendAction_to_from_(action, None, None))


def _dispatch_history_search_key_equivalent(event, delegate) -> bool:
    """Trigger ``startHistorySearch:`` on Ctrl-R while the overlay is focused."""
    if delegate is None:
        return False
    flags = int(event.modifierFlags()) & int(
        NSEventModifierFlagDeviceIndependentFlagsMask
    )
    characters = event.charactersIgnoringModifiers() or ""
    if not is_history_search_key(
        str(characters),
        command=bool(flags & int(NSEventModifierFlagCommand)),
        control=bool(flags & int(NSEventModifierFlagControl)),
        option=bool(flags & int(NSEventModifierFlagOption)),
        shift=bool(flags & int(NSEventModifierFlagShift)),
    ):
        return False
    delegate.startHistorySearch_(None)
    return True


def _event_mask() -> int:
    return (
        CGEventMaskBit(kCGEventKeyDown)
        | CGEventMaskBit(kCGEventKeyUp)
        | CGEventMaskBit(kCGEventFlagsChanged)
    )


def _event_type_name(event_type: int) -> str:
    names = {
        int(kCGEventFlagsChanged): "flagsChanged",
        int(kCGEventKeyDown): "keyDown",
        int(kCGEventKeyUp): "keyUp",
        int(kCGEventTapDisabledByTimeout): "tapDisabledByTimeout",
        int(kCGEventTapDisabledByUserInput): "tapDisabledByUserInput",
    }
    return names.get(int(event_type), f"type:{event_type}")


def _resolve_configured_chord(
    controller: SpottyBunnyController,
    *,
    on_resolved: Callable[[], None] | None = None,
) -> None:
    """Refresh ``controller.chord_keys`` from the configured hotkey choice.

    Pinned choices (``control``/``option``/``command``) resolve synchronously
    with no subprocess call. ``auto`` probes connected keyboards
    (``has_external_keyboard``, an ``ioreg`` subprocess) off the main thread
    via ``controller._io``, so calling this periodically (see
    :func:`_check_event_tap_health`) lets Spotty Bunny pick up an external
    keyboard being plugged in or unplugged without a restart or blocking
    chord delivery / panel UI on the AppKit main thread.

    ``on_resolved``, when given, runs once ``controller.chord_keys`` reflects
    this call's choice — immediately for pinned choices, or after the
    ``auto`` probe's result lands on the main thread. Callers that need to
    report the resolved chord (e.g. the startup banner) should use this
    instead of reading ``controller.chord_keys`` right after calling, which
    would still be the stale default while an ``auto`` probe is in flight.
    """
    try:
        choice = load_spotty_bunny_hotkey()
    except ValueError:
        logger.exception("invalid spotty_bunny_hotkey config value; using auto")
        choice = "auto"
    controller.hotkey_choice = choice

    if choice != "auto":
        _apply_resolved_chord(controller, choice, has_external_keyboard=False)
        if on_resolved is not None:
            on_resolved()
        return

    def apply(result: object) -> None:
        external = bool(result) if isinstance(result, bool) else False

        def _apply_and_notify() -> None:
            _apply_resolved_chord(controller, choice, has_external_keyboard=external)
            if on_resolved is not None:
                on_resolved()

        _run_on_main(_apply_and_notify)

    controller._io.submit(has_external_keyboard, apply)


def _apply_resolved_chord(
    controller: SpottyBunnyController, choice: str, *, has_external_keyboard: bool
) -> None:
    try:
        chord_keys = resolve_chord_keys(
            choice, has_external_keyboard=has_external_keyboard
        )
    except ValueError:
        logger.exception("could not resolve hotkey choice %r; using Control", choice)
        chord_keys = CONTROL_CHORD_KEYS
    if chord_keys != controller.chord_keys:
        logger.info(
            "Spotty Bunny hotkey chord: %s (choice=%s)", chord_keys.name, choice
        )
        controller.chord = ChordTracker()
    controller.chord_keys = chord_keys


def _check_event_tap_health(controller: SpottyBunnyController) -> None:
    """Re-enable or reinstall the tap when macOS disables it silently."""
    _record_runtime_grant()
    _resolve_configured_chord(controller)
    _note_hid_activity(controller)
    _note_secure_input(controller)
    _persist_tap_activity(controller, chord=False)
    tap = controller.tap
    action = decide_tap_health_check(
        tap_is_none=tap is None,
        tap_enabled=_event_tap_enabled(tap) if tap is not None else False,
    )
    if action == "reinstall":
        grants_block = _note_grant_blocked_tap(failures=0, quiet=True)
        logger.warning(
            "event tap health check: tap missing; reinstalling%s",
            " (grants still look missing; trying in case they took effect)"
            if grants_block
            else "",
        )
        # Always attempt a rebuild: macOS may need a new tap after the user
        # re-authorizes, and Create can succeed even when a prior preflight
        # still looks false. Do not count failures toward KeepAlive exit while
        # grants are the diagnosis (bunnify#686).
        _reinstall_event_tap(controller, count_failure=not grants_block)
        return
    if action == "ok":
        # Only a tap still enabled a full interval after the last heal counts
        # as recovered; a reinstall that macOS disables again must keep counting.
        if _event_tap_silent_while_typing(controller):
            controller._silent_tap_streak += 1
            health = read_spotty_bunny_health()
            already_silent = health is not None and health.tap == TAP_STATE_SILENT
            # One quiet check can be a password prompt the Secure Input poll
            # missed. Heal only after a second consecutive silent check.
            if controller._silent_tap_streak < 2 and not already_silent:
                logger.warning(
                    "event tap health check: tap quiet while the keyboard is "
                    "in use; confirming on the next check before rebuilding"
                )
                try_write_spotty_bunny_health(tap=TAP_STATE_OK)
                return
            _heal_silent_event_tap(controller)
            return
        # Idle is not evidence the tap recovered. Keep the suspicion until a
        # tap event or Secure Input explains the quiet check.
        if _event_tap_silence_explained(controller):
            controller._silent_tap_streak = 0
        health = read_spotty_bunny_health()
        awaiting_recovery = controller._awaiting_tap_event or (
            health is not None
            and (health.tap == TAP_STATE_SILENT or health.awaiting_tap_event)
        )
        recovered_at = controller._last_tap_event_at
        snapshot_event_at = None if health is None else health.last_event_at
        snapshot_ok = health is not None and health.tap == TAP_STATE_OK
        if (
            awaiting_recovery
            and recovered_at is not None
            and (
                not snapshot_ok
                or snapshot_event_at is None
                or recovered_at > snapshot_event_at
            )
        ):
            # The tap delivered an event, but the recovery snapshot may not
            # have been persisted. Retry until that write succeeds.
            written = try_write_spotty_bunny_health(
                awaiting_tap_event=False,
                last_event_at=recovered_at,
                records_events=True,
                reinstall_failures=0,
                tap=TAP_STATE_OK,
            )
            if written is not None:
                controller._awaiting_tap_event = False
                controller._last_tap_event_persisted_at = recovered_at
                reset_reinstall_failures()
            return
        if awaiting_recovery:
            # A silent heal is not recovered until the tap delivers an event.
            if (
                health is None
                or health.tap != TAP_STATE_SILENT
                or not health.awaiting_tap_event
            ):
                try_write_spotty_bunny_health(
                    awaiting_tap_event=True, tap=TAP_STATE_SILENT
                )
            return
        try_write_spotty_bunny_health(tap=TAP_STATE_OK, reinstall_failures=0)
        reset_reinstall_failures()
        return
    logger.warning("event tap health check: tap disabled; re-enabling")
    if tap is None:
        raise RuntimeError("event tap health check ran without a tap")
    CGEventTapEnable(tap, True)
    if _event_tap_enabled(tap):
        try_write_spotty_bunny_health(tap=_success_tap_state(controller))
        return
    grants_ok = not _note_grant_blocked_tap(failures=0, quiet=True)
    failures, should_exit = process_reinstall_failure(
        read_spotty_bunny_health(), grants_ok=grants_ok
    )
    written = try_write_spotty_bunny_health(
        tap=TAP_STATE_DISABLED, reinstall_failures=failures
    )
    if should_exit:
        # Re-check grants at the exit threshold: permissions may have changed
        # since the first diagnosis on this pass. Returns True when grants
        # block KeepAlive exit — fall through to rebuild (same as when grants
        # were missing from the first check). Otherwise os._exit and never
        # returns.
        if written is None:
            logger.error(
                "could not publish the disabled tap snapshot; exiting so "
                "launchd can restart the overlay"
            )
        _exit_after_tap_failure(failures)
    grants_still_block = (not grants_ok) or _note_grant_blocked_tap(
        failures=failures, quiet=True
    )
    logger.warning(
        "event tap health check: re-enable failed; reinstalling%s",
        " (grants still look missing; trying in case they took effect)"
        if grants_still_block
        else "",
    )
    _reinstall_event_tap(controller, count_failure=False)


def _create_event_tap_callback(
    controller: SpottyBunnyController,
    *,
    tap_holder: dict[str, object],
) -> object:
    def callback(_proxy, event_type, event, _refcon):
        tap = tap_holder.get("tap")
        if event_type in (
            kCGEventTapDisabledByTimeout,
            kCGEventTapDisabledByUserInput,
        ):
            logger.warning(
                "event tap disabled (%s); re-enabling",
                _event_type_name(event_type),
            )
            if tap is not None:
                CGEventTapEnable(tap, True)
                if _event_tap_enabled(tap):
                    try_write_spotty_bunny_health(tap=_success_tap_state(controller))
                else:
                    _run_on_main(
                        lambda: _reinstall_event_tap(controller, count_failure=False)
                    )
            else:
                try_write_spotty_bunny_health(tap=TAP_STATE_DISABLED)
            return event
        _note_tap_event(controller)
        keycode = int(CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode))
        flags = int(CGEventGetFlags(event))
        chord_keys = controller.chord_keys
        hid_left = _control_key_down(chord_keys.left_keycode)
        hid_right = _control_key_down(chord_keys.right_keycode)
        flag_left = bool(flags & chord_keys.left_device_mask)
        flag_right = bool(flags & chord_keys.right_device_mask)
        key_name = _describe_event_key(keycode, flags)
        if keycode == ESCAPE_KEYCODE:
            if event_type == kCGEventKeyDown and controller.visible:
                logger.info("tap Escape → dismiss")
                _run_on_main(lambda: controller.dismissWithEscape_(None))
            elif event_type == kCGEventKeyUp:
                _run_on_main(lambda: controller.releaseEscape_(None))
            return event
        if event_type != kCGEventFlagsChanged:
            logger.debug(
                "tap %s %s keycode=%s hid left=%s right=%s (ignored for chord)",
                _event_type_name(event_type),
                key_name,
                keycode,
                hid_left,
                hid_right,
            )
            return event
        fired = apply_control_event(
            controller.chord,
            keycode=keycode,
            hid_left=hid_left,
            hid_right=hid_right,
            flag_left=flag_left,
            flag_right=flag_right,
            control_flag=bool(flags & _chord_modifier_flag_mask(chord_keys)),
            flags_changed=True,
            left_keycode=chord_keys.left_keycode,
            right_keycode=chord_keys.right_keycode,
        )
        logger.debug(
            "tap %s %s keycode=%s flags=0x%x hid L=%s R=%s flag L=%s R=%s "
            "tracker L=%s R=%s fired=%s",
            _event_type_name(event_type),
            key_name,
            keycode,
            flags,
            hid_left,
            hid_right,
            flag_left,
            flag_right,
            controller.chord.held_left,
            controller.chord.held_right,
            fired,
        )
        if fired:
            logger.info(
                "chord complete %s keycode=%s tracker left=%s right=%s",
                key_name,
                keycode,
                controller.chord.held_left,
                controller.chord.held_right,
            )

            _note_chord_activity(controller)
            _run_on_main(controller.toggle)
        return event

    return callback


@cache
def _described_running_interpreter() -> InterpreterIdentity:
    """Hash/version the running interpreter once per process.

    Health-check timers call grant diagnosis repeatedly; describe_interpreter
    hashes binaries and may run ``python --version`` (15s timeout), which must
    not run on every AppKit tick. The binary cannot change while this process
    lives; Accessibility / Input Monitoring preflights stay uncached.
    """
    return describe_interpreter(interpreter_for_running_overlay())


def _diagnose_own_tcc_grant():
    """Compare this process's grants with the recorded interpreter identity."""
    try:
        current = _described_running_interpreter()
    except OSError, ValueError:
        logger.exception("could not describe the running interpreter for TCC diagnosis")
        # Resolve so the path matches describe_interpreter / the grant record
        # (recorded paths are always resolved; a bare sys.executable can be a
        # symlink and would falsely look like interpreter_moved).
        return diagnose_grant(
            accessibility=bool(AXIsProcessTrusted()),
            current=InterpreterIdentity(
                path=str(Path(sys.executable).resolve()),
                sha256=None,
                version=None,
            ),
            input_monitoring=bool(CGPreflightListenEventAccess()),
            recorded=read_recorded_grant(),
        )
    return diagnose_grant(
        accessibility=bool(AXIsProcessTrusted()),
        current=current,
        input_monitoring=bool(CGPreflightListenEventAccess()),
        recorded=read_recorded_grant(),
    )


def _event_tap_enabled(tap: object) -> bool:
    return bool(CGEventTapIsEnabled(tap))


def _event_tap_silent_while_typing(controller: SpottyBunnyController) -> bool:
    """True when the tap is enabled but has gone quiet while the user types."""
    if _note_secure_input(controller):
        return False
    now = time.time()
    _note_hid_activity(controller)
    last_hid = controller._last_hid_active_at
    if last_hid is None or now - last_hid > TAP_HEALTH_CHECK_INTERVAL_S:
        return False
    last = controller._last_tap_event_at
    started = controller._tap_started_at
    health = read_spotty_bunny_health()
    if started is None and health is not None:
        started = health.started_at
    secure_input_at = controller._last_secure_input_at
    if health is not None and health.secure_input_at is not None:
        if secure_input_at is None or health.secure_input_at > secure_input_at:
            secure_input_at = health.secure_input_at
    probe = SpottyBunnyHealth(
        last_chord_at=None,
        last_event_at=last,
        records_events=True,
        reinstall_failures=0,
        secure_input_at=secure_input_at,
        started_at=started,
        tap=TAP_STATE_OK,
        updated_at=now,
    )
    # The user typed during this check interval. Pass a current idle sample so
    # tap_silent_problem judges the tap, not whether a key is down right now.
    return tap_silent_problem(probe, hid_idle_s=0.0, now=now) is not None


def _event_tap_silence_explained(controller: SpottyBunnyController) -> bool:
    """True when a quiet tap is explained by a recent event or Secure Input."""
    if secure_event_input_enabled():
        return True
    now = time.time()
    last_event = controller._last_tap_event_at
    if last_event is not None and now - last_event <= TAP_SILENT_AFTER_S:
        return True
    secure_at = controller._last_secure_input_at
    health = read_spotty_bunny_health()
    if health is not None and health.secure_input_at is not None:
        if secure_at is None or health.secure_input_at > secure_at:
            secure_at = health.secure_input_at
    return secure_at is not None and now - secure_at <= TAP_SILENT_AFTER_S


def _exit_after_tap_failure(failures: int) -> bool:
    """Exit for KeepAlive restart, or return True when TCC grants block exit."""
    if _note_grant_blocked_tap(failures=failures):
        return True
    logger.error(
        "event tap stuck disabled or silent after %s consecutive failed heals; "
        "the hotkey is not working; exiting so launchd (KeepAlive) restarts "
        "spotty-bunny. If this repeats, run `bunnify doctor` to check "
        "Accessibility and Input Monitoring.",
        failures,
    )
    os._exit(1)


def _handle_reinstall_failure(
    *, count: bool = True, tap: str = TAP_STATE_MISSING
) -> None:
    if not count:
        try_write_spotty_bunny_health(tap=tap)
        return
    grants_ok = not _note_grant_blocked_tap(failures=0, quiet=True)
    failures, should_exit = process_reinstall_failure(
        read_spotty_bunny_health(), grants_ok=grants_ok
    )
    written = try_write_spotty_bunny_health(tap=tap, reinstall_failures=failures)
    if should_exit:
        if written is None:
            logger.error(
                "could not publish the failed tap snapshot; exiting so "
                "launchd can restart the overlay"
            )
        _exit_after_tap_failure(failures)


def _heal_silent_event_tap(controller: SpottyBunnyController) -> None:
    """Rebuild a tap that stayed enabled but stopped delivering events."""
    logger.warning(
        "event tap health check: tap enabled but silent while the keyboard "
        "is in use; reinstalling"
    )
    grants_ok = not _note_grant_blocked_tap(failures=0, quiet=True)
    failures, should_exit = process_reinstall_failure(
        read_spotty_bunny_health(), grants_ok=grants_ok
    )
    controller._awaiting_tap_event = True
    # The event that proved the previous tap worked must not count as recovery.
    controller._last_tap_event_at = None
    written = try_write_spotty_bunny_health(
        awaiting_tap_event=True,
        tap=TAP_STATE_SILENT,
        reinstall_failures=failures,
    )
    if should_exit:
        if written is None:
            logger.error(
                "could not publish the silent tap snapshot; exiting so "
                "launchd can restart the overlay"
            )
        blocked = _exit_after_tap_failure(failures)
        if not blocked:
            return
    _reinstall_event_tap(controller, count_failure=False, success_tap=TAP_STATE_SILENT)


def _hid_idle_seconds() -> float | None:
    """Seconds since the last HID keyboard event, or None on failure."""
    try:
        return keyboard_idle_seconds(
            lambda event_type: CGEventSourceSecondsSinceLastEventType(
                kCGEventSourceStateHIDSystemState, event_type
            ),
            (
                int(kCGEventFlagsChanged),
                int(kCGEventKeyDown),
                int(kCGEventKeyUp),
            ),
        )
    except OSError, TypeError, ValueError:
        logger.debug("could not read HID idle time", exc_info=True)
        return None


def _install_event_tap(controller: SpottyBunnyController) -> bool:
    """Create, register, and enable the tap; return whether it is enabled.

    Raises SpottyBunnyEventTapError when no tap can be created at all. A tap
    that is created but stays disabled (typically missing grants) returns False.
    """
    tap_holder: dict[str, object] = {}
    callback = _create_event_tap_callback(controller, tap_holder=tap_holder)
    CGRequestListenEventAccess()
    tap = CGEventTapCreate(
        kCGSessionEventTap,
        kCGHeadInsertEventTap,
        kCGEventTapOptionListenOnly,
        _event_mask(),
        callback,
        None,
    )
    tap_kind = "session"
    if tap is None:
        logger.info("session event tap unavailable; trying HID tap")
        tap = CGEventTapCreate(
            kCGHIDEventTap,
            kCGHeadInsertEventTap,
            kCGEventTapOptionListenOnly,
            _event_mask(),
            callback,
            None,
        )
        tap_kind = "hid"
    if tap is None:
        logger.error("CGEventTapCreate returned None for session and HID")
        raise SpottyBunnyEventTapError("event tap was not created")
    logger.info("listen-only %s event tap installed", tap_kind)
    tap_holder["tap"] = tap
    source = CFMachPortCreateRunLoopSource(None, tap, 0)
    CFRunLoopAddSource(CFRunLoopGetCurrent(), source, kCFRunLoopCommonModes)
    CGEventTapEnable(tap, True)
    controller.callback = callback
    controller.source = source
    controller.tap = tap
    if _event_tap_enabled(tap):
        return True
    logger.warning("listen-only %s event tap installed but not enabled", tap_kind)
    return False


def _note_grant_blocked_tap(*, failures: int, quiet: bool = False) -> bool:
    """Log grant diagnosis; refuse KeepAlive exit under launchd only.

    Returns True when launchd should stay up instead of ``os._exit``. Foreground
    runs still get the doctor steps once per process, but return False so the
    heal-threshold exit remains. *quiet* skips the follow-up “still disabled”
    line when the caller already warns.
    """
    global _grant_keepalive_blocked_logged
    diagnosis = _diagnose_own_tcc_grant()
    if diagnosis.healthy or not grant_blocks_tap_keepalive(diagnosis.state):
        return False
    launchd = _started_by_launchd()
    if not _grant_keepalive_blocked_logged:
        detail = " ".join(diagnosis.lines)
        if launchd:
            logger.error(
                "event tap disabled (%s); staying up instead of KeepAlive-restart "
                "thrash — run `bunnify doctor` and re-authorize. %s",
                diagnosis.state,
                detail,
            )
            if failures:
                logger.error(
                    "event tap heal failures so far: %s (not exiting while grants "
                    "are missing)",
                    failures,
                )
        else:
            logger.error(
                "event tap disabled (%s); run `bunnify doctor` and re-authorize. %s",
                diagnosis.state,
                detail,
            )
        _grant_keepalive_blocked_logged = True
    elif not quiet:
        if launchd:
            logger.error(
                "event tap still disabled (%s); not exiting for KeepAlive restart",
                diagnosis.state,
            )
        else:
            logger.error("event tap still disabled (%s)", diagnosis.state)
    return launchd


def _note_hid_activity(controller: SpottyBunnyController) -> None:
    """Remember recent keyboard activity across the health-check interval."""
    idle = _hid_idle_seconds()
    if idle is None or idle > HID_ACTIVE_WITHIN_S:
        return
    controller._last_hid_active_at = time.time() - idle


def _note_secure_input(controller: SpottyBunnyController) -> bool:
    """Remember that Secure Input is on, and return whether it currently is."""
    if not secure_event_input_enabled():
        return False
    observed_at = time.time()
    controller._last_secure_input_at = observed_at
    health = read_spotty_bunny_health()
    tap = TAP_STATE_OK if health is None else health.tap
    try_write_spotty_bunny_health(secure_input_at=observed_at, tap=tap)
    return True


def _note_chord_activity(controller: SpottyBunnyController) -> None:
    """Record a completed chord in memory. The tap callback must not write health."""
    controller._last_chord_at = time.time()


def _note_tap_event(controller: SpottyBunnyController) -> None:
    """Record a tap event in memory. The callback must not touch the health file."""
    controller._last_tap_event_at = time.time()


def _record_runtime_grant(*, time_fn: Callable[[], float] = time.time) -> None:
    """Publish this process's own grants: a terminal probe sees the terminal's."""
    global _last_runtime_grant
    executable = _own_executable()
    if executable is None:
        return
    grant = RuntimeGrant(
        accessibility=bool(AXIsProcessTrusted()),
        executable=executable,
        input_monitoring=bool(CGPreflightListenEventAccess()),
        launchd=os.environ.get("XPC_SERVICE_NAME") == AGENT_LABEL,
        pid=os.getpid(),
        updated_at=time_fn(),
    )
    if runtime_grant_due(_last_runtime_grant, grant) and write_runtime_grant(grant):
        _last_runtime_grant = grant


def _record_tap_activity(controller: SpottyBunnyController, *, chord: bool) -> None:
    _note_tap_event(controller)
    _persist_tap_activity(controller, chord=chord)


def _register_wake_observer(controller: SpottyBunnyController) -> None:
    center = NSWorkspace.sharedWorkspace().notificationCenter()
    center.addObserver_selector_name_object_(
        controller,
        "workspaceDidWake:",
        NSWorkspaceDidWakeNotification,
        None,
    )


def _reinstall_event_tap(
    controller: SpottyBunnyController,
    *,
    count_failure: bool = True,
    success_tap: str = TAP_STATE_OK,
) -> None:
    """Rebuild the tap; a failure counts toward the exit budget if *count_failure*.

    The budget counts failed health checks, so only a health check that has not
    already counted passes True. Event-driven rebuilds (tap callback, wake) pass
    False: a failure there leaves the tap disabled for the next check to count.
    A silent-tap heal passes ``success_tap=silent`` so a successful rebuild
    stays marked silent until the tap delivers a real event.
    """
    prior = read_spotty_bunny_health()
    keep_silent = controller._awaiting_tap_event or (
        prior is not None
        and (prior.tap == TAP_STATE_SILENT or prior.awaiting_tap_event)
    )
    try_write_spotty_bunny_health(tap=TAP_STATE_REINSTALLING)
    try:
        _teardown_event_tap(controller)
        if keep_silent:
            # An event from the tap being replaced must not confirm the new one.
            controller._last_tap_event_at = None
        enabled = _install_event_tap(controller)
    except SpottyBunnyEventTapError:
        _handle_reinstall_failure(count=count_failure)
        return
    except Exception:
        logger.exception("event tap reinstall failed unexpectedly")
        _handle_reinstall_failure(count=count_failure)
        return
    if not enabled:
        _handle_reinstall_failure(count=count_failure, tap=TAP_STATE_DISABLED)
        return
    tap = TAP_STATE_SILENT if keep_silent else success_tap
    try_write_spotty_bunny_health(tap=tap)


def _schedule_common_mode_timer(
    controller: SpottyBunnyController,
    interval: float,
    selector: str,
    *,
    repeats: bool,
) -> object:
    """Run on the main loop in common modes, including menus and modal panels.

    ``scheduledTimer`` uses only the default mode. The event tap is installed
    in common modes, so a default-mode timer can stall while keys still arrive
    and leave the health snapshot stale.
    """
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
        interval,
        controller,
        selector,
        None,
        repeats,
    )
    NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
    return timer


def _schedule_default_browser_checks(controller: SpottyBunnyController) -> None:
    """Check once shortly after the overlay starts (login), then when due."""
    for interval, selector, repeats in (
        (FIRST_CHECK_DELAY_S, "checkDefaultBrowser:", False),
        (POLL_INTERVAL_S, "pollDefaultBrowser:", True),
    ):
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            interval,
            controller,
            selector,
            None,
            repeats,
        )


def _schedule_secure_input_polls(controller: SpottyBunnyController) -> None:
    """Sample Secure Input more often than the silent-tap idle window."""
    controller._secure_input_timer = _schedule_common_mode_timer(
        controller,
        SECURE_INPUT_POLL_INTERVAL_S,
        "pollSecureInput:",
        repeats=True,
    )


def _schedule_tap_activity_persists(controller: SpottyBunnyController) -> None:
    """Persist tap activity on the main thread, off the event-tap callback."""
    controller._tap_activity_timer = _schedule_common_mode_timer(
        controller,
        EVENT_PERSIST_INTERVAL_S,
        "persistTapActivity:",
        repeats=True,
    )


def _schedule_tap_health_checks(controller: SpottyBunnyController) -> None:
    controller._tap_health_timer = _schedule_common_mode_timer(
        controller,
        TAP_HEALTH_CHECK_INTERVAL_S,
        "checkEventTapHealth:",
        repeats=True,
    )


def _started_by_launchd() -> bool:
    """True when this overlay was started by the Spotty Bunny LaunchAgent."""
    return os.environ.get("XPC_SERVICE_NAME") == AGENT_LABEL


def _startup_event_tap(controller: SpottyBunnyController) -> bool:
    """Install the chord tap at launch; stay up only under launchd + TCC miss.

    Create-None used to exit (cli → KeepAlive thrash). Under launchd, stay up
    when grants explain the failure. A foreground ``spotty-bunny`` always
    re-raises so the CLI still prints ``EVENT_TAP_FAILED_MESSAGE``
    (bunnify#686).
    """
    try:
        return _install_event_tap(controller)
    except SpottyBunnyEventTapError:
        logger.exception("event tap was not created")
        controller.tap = None
        if not _started_by_launchd() or not _note_grant_blocked_tap(failures=0):
            raise
        return False


def _startup_tap_publication(
    prior: SpottyBunnyHealth | None, *, tap_missing: bool, tap_ok: bool
) -> tuple[str, bool]:
    """Choose the startup tap snapshot and whether recovery still needs an event.

    An enabled tap is not confirmed recovery when the previous process left the
    tap silent. The successor stays silent until it records a real event.
    """
    awaiting = prior is not None and (
        prior.tap == TAP_STATE_SILENT or prior.awaiting_tap_event
    )
    if tap_ok:
        if awaiting:
            return TAP_STATE_SILENT, True
        return TAP_STATE_OK, False
    if tap_missing:
        return TAP_STATE_MISSING, awaiting
    return TAP_STATE_DISABLED, awaiting


def _success_tap_state(
    controller: SpottyBunnyController, *, requested: str = TAP_STATE_OK
) -> str:
    """Keep ``silent`` until the tap delivers a real event."""
    if requested == TAP_STATE_SILENT or controller._awaiting_tap_event:
        return TAP_STATE_SILENT
    health = read_spotty_bunny_health()
    if health is not None and (
        health.tap == TAP_STATE_SILENT or health.awaiting_tap_event
    ):
        return TAP_STATE_SILENT
    return requested


def _teardown_event_tap(controller: SpottyBunnyController) -> None:
    tap = controller.tap
    source = controller.source
    if tap is not None:
        CGEventTapEnable(tap, False)
        CFMachPortInvalidate(tap)
    if source is not None:
        CFRunLoopRemoveSource(CFRunLoopGetCurrent(), source, kCFRunLoopCommonModes)
    controller.callback = None
    controller.source = None
    controller.tap = None


def _install_edit_menu() -> None:
    """Install a hidden Edit menu so Command cut/copy/paste reach the field editor."""
    main = NSMenu.alloc().initWithTitle_("MainMenu")
    edit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Edit", None, "")
    edit_menu = NSMenu.alloc().initWithTitle_("Edit")
    command = int(NSEventModifierFlagCommand)
    command_shift = command | int(NSEventModifierFlagShift)
    for title, action, key, modifiers in (
        ("Undo", "undo:", "z", command),
        ("Redo", "redo:", "z", command_shift),
        ("Cut", "cut:", "x", command),
        ("Copy", "copy:", "c", command),
        ("Paste", "paste:", "v", command),
        ("Select All", "selectAll:", "a", command),
    ):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            title, action, key
        )
        item.setKeyEquivalentModifierMask_(modifiers)
        edit_menu.addItem_(item)
    edit_item.setSubmenu_(edit_menu)
    main.addItem_(edit_item)
    NSApp.setMainMenu_(main)


@cache
def _own_executable() -> str | None:
    return process_executable(os.getpid())


def _persist_tap_activity(controller: SpottyBunnyController, *, chord: bool) -> None:
    """Write the latest in-memory tap timestamps to the health snapshot."""
    event_at = controller._last_tap_event_at
    chord_at = controller._last_chord_at
    chord_pending = isinstance(chord_at, float) and chord_at > float(
        controller._last_chord_persisted_at or 0.0
    )
    if event_at is None and not chord and not chord_pending:
        return
    now = time.time()
    first = controller._last_tap_event_persisted_at == 0.0
    due = now - controller._last_tap_event_persisted_at >= EVENT_PERSIST_INTERVAL_S
    newer = event_at is not None and event_at > controller._last_tap_event_persisted_at
    if not (chord or chord_pending or ((first or due) and newer)):
        return
    last_attempt = controller._last_tap_persist_attempt_at
    if (
        not chord
        and not chord_pending
        and last_attempt
        and now - last_attempt < EVENT_PERSIST_INTERVAL_S
    ):
        return
    controller._last_tap_persist_attempt_at = now
    health = read_spotty_bunny_health()
    failed_tap = health is not None and health.tap in _FAILED_TAP_STATES
    awaiting_recovery = controller._awaiting_tap_event or (
        health is not None
        and (health.tap == TAP_STATE_SILENT or health.awaiting_tap_event)
    )
    # A chord recorded before a rebuild is not an event from the current tap.
    recovered_from_silent = (
        (not failed_tap) and awaiting_recovery and event_at is not None
    )
    if event_at is None:
        tap = (
            health.tap
            if health is not None
            else (TAP_STATE_SILENT if awaiting_recovery else TAP_STATE_OK)
        )
        written = try_write_spotty_bunny_health(
            last_chord_at=chord_at if chord_pending else (now if chord else None),
            tap=tap,
        )
        if written is None:
            return
        if chord_pending and isinstance(chord_at, float):
            controller._last_chord_persisted_at = chord_at
        return
    written = try_write_spotty_bunny_health(
        awaiting_tap_event=False if recovered_from_silent else None,
        last_chord_at=chord_at if chord_pending else (now if chord else None),
        last_event_at=event_at,
        records_events=True,
        reinstall_failures=0 if recovered_from_silent else None,
        tap=(
            health.tap
            if failed_tap and health is not None
            else TAP_STATE_SILENT
            if awaiting_recovery and not recovered_from_silent
            else TAP_STATE_OK
        ),
    )
    if written is None:
        return
    if recovered_from_silent:
        controller._awaiting_tap_event = False
        reset_reinstall_failures()
    if chord_pending and isinstance(chord_at, float):
        controller._last_chord_persisted_at = chord_at
    controller._last_tap_event_persisted_at = now


def _post_wake_event() -> None:
    """Wake NSApp.run() so NSApp.stop_ takes effect."""
    other_event = getattr(NSEvent, WAKE_EVENT_SELECTOR)
    post_application_wake_event(
        event_type=NSEventTypeApplicationDefined,
        ns_app=NSApp,
        other_event=other_event,
    )


def _publish_startup_tap_health(
    controller: SpottyBunnyController, *, awaiting: bool, tap_state: str
) -> None:
    """Record a fresh tap snapshot so doctor ignores the previous process."""
    controller._tap_started_at = time.time()
    controller._last_chord_at = None
    controller._last_chord_persisted_at = 0.0
    controller._last_tap_event_at = None
    controller._last_tap_event_persisted_at = 0.0
    controller._last_tap_persist_attempt_at = 0.0
    # Hand the write an empty snapshot: a default write keeps the previous
    # process's last_event_at, which would look like this tap had already
    # delivered events.
    try_write_spotty_bunny_health(
        awaiting_tap_event=awaiting,
        previous=SpottyBunnyHealth(
            awaiting_tap_event=awaiting,
            last_chord_at=None,
            last_event_at=None,
            records_events=True,
            reinstall_failures=0,
            started_at=controller._tap_started_at,
            tap=tap_state,
            updated_at=0.0,
        ),
        records_events=True,
        reinstall_failures=0,
        started_at=controller._tap_started_at,
        tap=tap_state,
    )


def _quit_on_sigint(_signum: int) -> None:
    logger.info("SIGINT received; stopping NSApp")
    quit_ns_app(ns_app=NSApp, post_wake=_post_wake_event)


def _run_on_main(fn: object) -> None:
    """Run *fn* on the AppKit thread (completion callbacks arrive off-main)."""
    callback = fn if callable(fn) else lambda: None
    if NSThread.isMainThread():
        callback()
        return
    NSOperationQueue.mainQueue().addOperationWithBlock_(callback)
