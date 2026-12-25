from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import unittest
from concurrent.futures import Future
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from tests.test_backend import status_data
from waytail import backend

try:
    from waytail import panel
except (ImportError, ValueError):
    if os.environ.get("WAYTAIL_REQUIRE_GTK_TESTS") == "1":
        raise
    panel = None


def require_display() -> None:
    # Once PyGObject has initialised GTK at import, init_check()
    # succeeds whether or not a display was opened.
    if panel.Gtk.init_check() and panel.Gdk.Display.get_default() is not None:
        return
    if os.environ.get("WAYTAIL_REQUIRE_GTK_TESTS") == "1":
        raise RuntimeError("The GTK test job requires a display")
    raise unittest.SkipTest("A GTK display is required")


def use_temporary_state(test: unittest.TestCase) -> None:
    # Rendering an active exit node records it, which must not reach the
    # home directory of whoever runs the tests.
    directory = TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    patcher = patch.dict(os.environ, {"XDG_STATE_HOME": directory.name})
    patcher.start()
    test.addCleanup(patcher.stop)


@unittest.skipIf(panel is None, "GTK4 and gtk4-layer-shell are required")
class LifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # These tests present a real window, so they only run with
        # WAYTAIL_REQUIRE_GTK_TESTS=1, which the virtual-display run sets.
        if os.environ.get("WAYTAIL_REQUIRE_GTK_TESTS") != "1":
            raise unittest.SkipTest("WAYTAIL_REQUIRE_GTK_TESTS=1 is required")
        require_display()

    def setUp(self) -> None:
        use_temporary_state(self)
        with patch("waytail.backend.run_tailscale", return_value=json.dumps(status_data())):
            status = backend.load_status()
        self.load_status = Mock(return_value=status)
        self.refresh_waybar = Mock()
        for patcher in (
            patch.object(panel, "Gtk4LayerShell"),
            patch.object(panel.GLib, "timeout_add_seconds"),
            patch.object(panel.subprocess, "run", side_effect=OSError("hyprctl is missing")),
            patch.object(panel, "load_full_status", self.load_status),
            patch.object(panel, "refresh_waybar", self.refresh_waybar),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.application = panel.WaytailApplication()
        self.application.set_application_id("com.stackrot.waytail.tests.lifecycle")
        self.application.set_flags(panel.Gio.ApplicationFlags.NON_UNIQUE)
        # Cleanups run in reverse: join the worker, dispatch what it queued
        # for the closed window, and only then drop the patches.
        self.addCleanup(self.drain_main_context)
        self.addCleanup(self.application.executor.shutdown)

    @staticmethod
    def drain_main_context() -> None:
        context = panel.GLib.MainContext.default()
        for _ in range(100):
            if not context.iteration(False):
                break

    def run_steps(self, *steps) -> int:
        # Runs the application, taking each (ready, act) step once ready holds.
        remaining = list(steps)
        timed_out = []

        def advance() -> bool:
            window = self.application.window
            if window is None or not remaining[0][0](window):
                return panel.GLib.SOURCE_CONTINUE
            remaining.pop(0)[1](window)
            return bool(remaining)

        def give_up() -> bool:
            timed_out.append(True)
            self.application.quit()
            return panel.GLib.SOURCE_REMOVE

        sources = (panel.GLib.timeout_add(5, advance), panel.GLib.timeout_add(10_000, give_up))
        try:
            exit_code = self.application.run([])
        finally:
            context = panel.GLib.MainContext.default()
            for source in sources:
                if context.find_source_by_id(source) is not None:
                    panel.GLib.source_remove(source)
        self.assertFalse(timed_out, "the panel never closed")
        self.assertFalse(remaining, "the panel closed before every step ran")
        return exit_code

    def test_panel_runs_an_action_and_closes_on_the_next_activation(self) -> None:
        action = Mock()
        hostnames = []

        def close(window) -> None:
            hostnames.append(window.hostname.get_text())
            self.application.activate()

        exit_code = self.run_steps(
            (lambda window: not window.busy, lambda window: window._run_action(action)),
            (lambda window: not window.busy, close),
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(hostnames, ["desktop"])
        action.assert_called_once_with()
        self.refresh_waybar.assert_called_once_with()
        self.assertEqual(self.load_status.call_count, 2)
        self.assertIsNone(self.application.window.get_application())

    def test_action_refreshes_waybar_when_the_panel_closes_first(self) -> None:
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def action() -> None:
            started.set()
            release.wait(10)

        exit_code = self.run_steps(
            (lambda window: not window.busy, lambda window: window._run_action(action)),
            (lambda _window: started.is_set(), lambda _window: self.application.activate()),
        )

        self.assertEqual(exit_code, 0)
        self.refresh_waybar.assert_not_called()
        release.set()
        self.application.executor.shutdown()
        self.refresh_waybar.assert_called_once_with()


@unittest.skipIf(panel is None, "GTK4 and gtk4-layer-shell are required")
class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        require_display()
        cls.application = panel.WaytailApplication()
        cls.application.set_application_id("com.stackrot.waytail.tests")
        cls.application.set_flags(panel.Gio.ApplicationFlags.NON_UNIQUE)
        cls.addClassCleanup(cls.application.executor.shutdown, wait=False, cancel_futures=True)
        cls.application.register(None)

    def setUp(self) -> None:
        use_temporary_state(self)
        for patcher in (
            patch.object(panel, "Gtk4LayerShell"),
            patch.object(panel.GLib, "timeout_add_seconds"),
            patch.object(panel.GLib, "idle_add"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.executor = Mock()
        self.task = Future()
        self.executor.submit.return_value = self.task
        self.window = panel.WaytailWindow(self.application, self.executor)
        self.addCleanup(self.window.destroy)
        with patch("waytail.backend.run_tailscale", return_value=json.dumps(status_data())):
            self.window.status = backend.load_status()
        self.window._render()

    def test_panel_uses_user_palette_colours(self) -> None:
        provider = panel.Gtk.CssProvider()
        display = panel.Gdk.Display.get_default()
        panel.Gtk.StyleContext.add_provider_for_display(
            display, provider, panel.Gtk.STYLE_PROVIDER_PRIORITY_USER + 1
        )
        self.addCleanup(panel.Gtk.StyleContext.remove_provider_for_display, display, provider)
        with TemporaryDirectory() as directory:
            stylesheet = Path(directory) / "theme.css"
            for colour in ("#243040", "#e0e8f0"):
                with self.subTest(colour=colour):
                    stylesheet.write_text(f"@define-color theme_fg_color {colour};\n")
                    provider.load_from_path(str(stylesheet))
                    expected = panel.Gdk.RGBA()
                    expected.parse(colour)
                    window = panel.WaytailWindow(self.application, self.executor)
                    self.addCleanup(window.destroy)

                    self.assertTrue(window.content.get_color().equal(expected))
                    self.assertTrue(window.hostname.get_color().equal(expected))

    def assert_controls_enabled(self) -> None:
        for button in (
            self.window.connection_button,
            self.window.refresh_button,
            self.window.clear_exit_button,
            self.window.direct_button,
            self.window.exits_list,
        ):
            self.assertTrue(button.get_sensitive())
        self.assertFalse(self.window.spinner.get_spinning())

    def test_failed_action_restores_exit_controls_and_allows_retry(self) -> None:
        self.window._run_action(backend.clear_exit_node)
        self.assertFalse(self.window.clear_exit_button.get_sensitive())
        self.assertFalse(self.window.exits_list.get_sensitive())
        self.task.set_exception(backend.WaytailError("Access denied"))

        self.window._finish_action(self.task)

        self.assert_controls_enabled()
        self.assertEqual(self.window.error.get_text(), "Access denied")
        self.executor.submit.return_value = Future()
        self.window.clear_exit_button.emit("clicked")
        self.assertEqual(self.executor.submit.call_count, 2)

    def fail_action(self) -> None:
        self.window._run_action(backend.connect)
        self.task.set_exception(backend.WaytailError("Access denied"))
        self.window._finish_action(self.task)

    def complete_refresh(self) -> None:
        # Finishes the refresh that the last submitted task stands for.
        self.task.set_result(self.window.status)
        self.window._finish_refresh(self.task)

    def next_task(self) -> None:
        self.task = Future()
        self.executor.submit.return_value = self.task

    def test_failed_action_stays_reported_through_background_refreshes(self) -> None:
        self.fail_action()

        for _ in range(2):
            self.next_task()
            self.window._scheduled_refresh()
            self.complete_refresh()

            self.assertEqual(self.window.error.get_text(), "Access denied")
            self.assertTrue(self.window.error.get_visible())

    def test_failed_background_refresh_keeps_a_failed_action(self) -> None:
        self.fail_action()
        self.next_task()
        self.window._scheduled_refresh()
        self.task.set_exception(backend.WaytailError("Daemon unavailable"))

        self.window._finish_refresh(self.task)

        self.assertEqual(self.window.error.get_text(), "Access denied")
        self.next_task()
        self.window._scheduled_refresh()
        self.complete_refresh()
        self.assertEqual(self.window.error.get_text(), "Access denied")

    def test_manual_refresh_clears_a_failed_action(self) -> None:
        self.fail_action()
        self.next_task()

        self.window.refresh_button.emit("clicked")
        self.complete_refresh()

        self.assertFalse(self.window.error.get_visible())

    def test_successful_action_clears_the_one_that_failed(self) -> None:
        self.fail_action()
        self.next_task()
        self.window._run_action(backend.connect)
        action = self.task
        action.set_result(None)
        self.next_task()

        self.window._finish_action(action)
        self.complete_refresh()

        self.assertFalse(self.window.error.get_visible())

    def test_bad_waybar_signal_is_reported_before_the_action(self) -> None:
        with patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": "abc"}):
            self.window._run_action(backend.clear_exit_node)

        self.executor.submit.assert_not_called()
        self.assert_controls_enabled()
        self.assertEqual(
            self.window.error.get_text(), "WAYTAIL_WAYBAR_SIGNAL must be an integer"
        )
        self.window._scheduled_refresh()
        self.complete_refresh()
        self.assertTrue(self.window.error.get_visible())

    def test_failed_refresh_after_action_restores_controls(self) -> None:
        self.window._run_action(backend.clear_exit_node)
        self.task.set_result(None)
        refresh = Future()
        self.executor.submit.return_value = refresh
        self.window._finish_action(self.task)
        refresh.set_exception(backend.WaytailError("Daemon unavailable"))

        self.window._finish_refresh(refresh)

        self.assert_controls_enabled()
        self.assertEqual(self.window.error.get_text(), "Daemon unavailable")

    def test_failed_first_load_replaces_the_loading_subtitle(self) -> None:
        first = Future()
        self.executor.submit.return_value = first
        window = panel.WaytailWindow(self.application, self.executor)
        self.addCleanup(window.destroy)
        first.set_exception(backend.WaytailError("Tailscale is not running"))

        window._finish_refresh(first)

        self.assertEqual(window.connection.get_text(), "Status unavailable")
        self.assertEqual(window.error.get_text(), "Tailscale is not running")

    def test_failed_refresh_keeps_the_earlier_subtitle(self) -> None:
        subtitle = self.window.connection.get_text()
        self.task.set_exception(backend.WaytailError("Daemon unavailable"))

        self.window._finish_refresh(self.task)

        self.assertEqual(self.window.connection.get_text(), subtitle)

    def test_run_panel_needs_a_display(self) -> None:
        with (
            patch.object(panel.Gdk.Display, "get_default", return_value=None),
            patch.object(panel, "WaytailApplication") as application,
            self.assertRaisesRegex(backend.WaytailError, "No display is available"),
        ):
            panel.run_panel()

        application.assert_not_called()

    def test_run_panel_returns_the_application_exit_code(self) -> None:
        with patch.object(panel, "WaytailApplication") as application:
            application.return_value.run.return_value = 3

            self.assertEqual(panel.run_panel(), 3)

        application.return_value.run.assert_called_once_with([])

    def test_only_unexpected_failures_print_a_traceback(self) -> None:
        for error, logged in (
            (backend.WaytailError("Access denied"), ""),
            (KeyError("Peer"), "KeyError: 'Peer'"),
        ):
            for start, finish in (
                (
                    lambda: self.window.refresh_button.emit("clicked"),
                    self.window._finish_refresh,
                ),
                (lambda: self.window._run_action(backend.disconnect), self.window._finish_action),
            ):
                with self.subTest(error=error, finish=finish.__name__):
                    task = Future()
                    self.executor.submit.return_value = task
                    start()
                    task.set_exception(error)
                    stderr = io.StringIO()

                    with redirect_stderr(stderr):
                        finish(task)

                    self.assertEqual(self.window.error.get_text(), str(error))
                    self.assertIn(logged, stderr.getvalue())
                    self.assertEqual(bool(stderr.getvalue()), bool(logged))

    def test_closed_window_schedules_no_more_work(self) -> None:
        self.window.destroy()

        self.window.refresh()
        self.window._scheduled_refresh()

        self.executor.submit.assert_not_called()
        self.assertFalse(self.window.busy)

    def test_action_finishing_after_close_schedules_no_refresh(self) -> None:
        self.window._run_action(backend.clear_exit_node)
        self.task.set_result(None)
        self.window.destroy()

        self.window._finish_action(self.task)

        self.executor.submit.assert_called_once_with(panel._apply, backend.clear_exit_node)

    @patch("waytail.panel.refresh_waybar")
    def test_worker_signals_waybar_after_the_change(self, refresh_waybar) -> None:
        operation = Mock(side_effect=lambda *_args: refresh_waybar.assert_not_called())

        panel._apply(operation, "100.64.0.3")

        operation.assert_called_once_with("100.64.0.3")
        refresh_waybar.assert_called_once_with()

    @patch("waytail.panel.refresh_waybar")
    def test_worker_leaves_waybar_alone_when_the_change_fails(self, refresh_waybar) -> None:
        operation = Mock(side_effect=backend.WaytailError("Access denied"))

        with self.assertRaisesRegex(backend.WaytailError, "Access denied"):
            panel._apply(operation)

        refresh_waybar.assert_not_called()

    def test_action_cannot_overlap_a_status_refresh(self) -> None:
        self.window.refresh()

        self.window._run_action(backend.disconnect)

        self.executor.submit.assert_called_once_with(panel.load_full_status)
        self.assertFalse(self.window.connection_button.get_sensitive())

    def test_refresh_preserves_expansion_when_devices_move_or_change(self) -> None:
        devices = self.window.status.devices
        self.window.devices_list.get_row_at_index(0).get_child().set_expanded(True)
        updated = replace(devices[0], hostname="renamed-laptop", rx=8192)
        self.window.status = replace(self.window.status, devices=(*devices[1:], updated))

        self.window._render()

        first = self.window.devices_list.get_row_at_index(0).get_child()
        last = self.window.devices_list.get_row_at_index(len(devices) - 1).get_child()
        self.assertFalse(first.get_expanded())
        self.assertTrue(last.get_expanded())
        self.assertIn("8.0 KiB", last.get_child().get_child_at(1, 4).get_text())

    def finish_refresh(self, status: backend.TailnetStatus) -> None:
        self.window.refresh()
        self.task.set_result(status)
        self.window._finish_refresh(self.task)

    def test_refresh_keeps_keyboard_focus_on_an_exit_row(self) -> None:
        index = next(i for i, node in enumerate(self.window.status.exit_nodes) if node.online)
        button = self.window.exits_list.get_row_at_index(index).get_child()
        button.grab_focus()

        self.finish_refresh(self.window.status)

        self.assertIs(self.window.exits_list.get_row_at_index(index).get_child(), button)
        self.assertIs(self.window.get_focus(), button)

    def test_refresh_keeps_focus_on_the_refresh_button(self) -> None:
        self.window.refresh_button.grab_focus()

        self.finish_refresh(self.window.status)

        self.assertIs(self.window.get_focus(), self.window.refresh_button)

    def test_refresh_keeps_a_text_selection_in_device_details(self) -> None:
        devices = self.window.status.devices
        row = self.window.devices_list.get_row_at_index(0)
        row.get_child().set_expanded(True)
        details = row.get_child().get_child()
        addresses = details.get_child_at(1, 2)
        addresses.grab_focus()
        addresses.select_region(0, 5)
        updated = replace(devices[0], rx=8192)

        self.finish_refresh(replace(self.window.status, devices=(updated, *devices[1:])))

        self.assertIs(self.window.devices_list.get_row_at_index(0), row)
        self.assertEqual(tuple(addresses.get_selection_bounds()), (True, 0, 5))
        self.assertIn("8.0 KiB", details.get_child_at(1, 4).get_text())

    def test_rows_updated_in_place_follow_the_new_status(self) -> None:
        devices = self.window.status.devices
        exits = self.window.status.exit_nodes
        index = next(i for i, node in enumerate(exits) if node.online and not node.active)
        offline = replace(devices[0], online=False, ip="")
        unavailable = replace(exits[index], online=False)
        status = replace(
            self.window.status,
            devices=(offline, *devices[1:]),
            exit_nodes=(*exits[:index], unavailable, *exits[index + 1 :]),
        )

        self.finish_refresh(status)

        details = self.window.devices_list.get_row_at_index(0).get_child().get_child()
        self.assertEqual(details.get_child_at(0, 3).get_text(), "Last seen")
        self.assertFalse(details.get_child_at(1, 5).get_sensitive())
        button = self.window.exits_list.get_row_at_index(index).get_child()
        self.assertFalse(button.get_sensitive())
        with patch.object(self.window, "_run_action") as action:
            self.window.exits_list.get_row_at_index(index).get_child().emit("clicked")
        action.assert_called_once_with(panel.set_exit_node, unavailable.ip)

    def test_exit_strip_warns_only_while_the_exit_node_is_offline(self) -> None:
        active = self.window.status.active_exit_node
        for online, text in (
            (False, "Exit node offline · London, United Kingdom"),
            (True, "Exit node · London, United Kingdom"),
        ):
            with self.subTest(online=online):
                self.window.status = replace(
                    self.window.status, active_exit_node=replace(active, online=online)
                )

                self.window._render()

                self.assertIn(text, self.window.active_exit_label.get_text())
                self.assertEqual(self.window.exit_strip.has_css_class("offline"), not online)

    def test_health_warnings_show_only_while_connected(self) -> None:
        status = replace(self.window.status, health=("DNS is broken", "Relay is down"))
        for state, text in (("Running", "DNS is broken\nRelay is down"), ("Stopped", "")):
            with self.subTest(state=state):
                self.window.status = replace(status, backend_state=state)

                self.window._render()

                self.assertEqual(self.window.health.get_text(), text)
                self.assertEqual(self.window.health.get_visible(), bool(text))

    def show_many_exits(self, recent: tuple[str, ...], count: int = 12) -> None:
        # Opens the exit list as a new panel would find it.
        node = replace(self.window.status.exit_nodes[0], active=False, online=True)
        exits = tuple(
            replace(node, key=f"exit-{i}", city=f"City {i:02}", ip=f"100.64.1.{i}")
            for i in range(count)
        )
        self.window.recent = recent
        self.window.status = replace(
            self.window.status, exit_nodes=exits, active_exit_node=None
        )
        self.window._render()

    def shown_exits(self) -> list[tuple[str, str]]:
        return [
            (row.section, row.exit_node.key)
            for row in panel._rows(self.window.exits_list)
            if self.window._filter_exit(row)
        ]

    def test_recent_exits_lead_the_full_list(self) -> None:
        self.show_many_exits(("exit-7", "gone", "exit-2"))

        rows = panel._rows(self.window.exits_list)
        self.assertEqual(self.shown_exits()[:2], [("Recent", "exit-7"), ("Recent", "exit-2")])
        self.assertEqual(len(rows), 14)
        self.assertEqual(rows[0].get_header().get_text(), "Recent")
        self.assertIsNone(rows[1].get_header())
        country = rows[2].exit_node.country
        self.assertEqual(rows[2].get_header().get_text(), country)
        self.assertEqual(rows[0].city.get_text(), f"City 07, {country}")
        self.assertEqual(rows[2].city.get_text(), "City 00")
        rows[0].button.emit("clicked")
        self.executor.submit.assert_called_once_with(
            panel._apply, backend.set_exit_node, "100.64.1.7"
        )

    def test_searching_shows_a_recent_exit_once(self) -> None:
        self.show_many_exits(("exit-7",))
        search = Mock()
        search.get_text.return_value = "city 07"

        self.window._search_changed(search)

        self.assertEqual([key for _section, key in self.shown_exits()], ["exit-7"])

    def test_short_exit_lists_have_no_recent_section(self) -> None:
        self.show_many_exits(("exit-2",), count=5)

        self.assertNotIn("Recent", {section for section, _key in self.shown_exits()})

    def test_active_exit_is_remembered_for_the_next_panel_only(self) -> None:
        self.assertEqual(self.window.recent, ())
        key = self.window.status.active_exit_node.key

        window = panel.WaytailWindow(self.application, self.executor)
        self.addCleanup(window.destroy)

        self.assertEqual(window.recent, (key,))
        self.assertIn(key, {node.key for node in self.window.status.exit_nodes})

    def test_offline_exit_is_not_remembered(self) -> None:
        active = self.window.status.active_exit_node
        gone = replace(active, key="peer|nGone1CNTRL", online=False)
        self.window.status = replace(self.window.status, active_exit_node=gone)

        self.window._render()

        self.assertEqual(panel.recent_exits(), (active.key,))

    def test_long_messages_wrap_instead_of_widening_the_panel(self) -> None:
        horizontal = panel.Gtk.Orientation.HORIZONTAL
        width = self.window.measure(horizontal, -1)[1]
        message = "The relay server could not be reached and might be unavailable. " * 4

        self.window._show_error(message)
        self.window.status = replace(self.window.status, health=(message,))
        self.window._render()

        self.assertEqual(self.window.measure(horizontal, -1)[1], width)

    def test_best_available_needs_an_online_exit_node(self) -> None:
        exits = self.window.status.exit_nodes
        offline = tuple(replace(node, online=False) for node in exits)
        for nodes, usable in ((exits, True), (offline, False), ((), False)):
            with self.subTest(nodes=len(nodes), usable=usable):
                self.window.status = replace(self.window.status, exit_nodes=nodes)
                self.window._render()
                self.assertEqual(self.window.best_button.get_sensitive(), usable)
        self.window.status = replace(self.window.status, exit_nodes=exits)
        self.window._render()

        self.window.best_button.emit("clicked")

        self.executor.submit.assert_called_once_with(
            panel._apply, backend.set_suggested_exit_node
        )
        self.assertFalse(self.window.best_button.get_sensitive())

    def test_lan_switch_shows_the_setting_without_changing_it(self) -> None:
        for allowed in (True, False, None):
            with self.subTest(allowed=allowed):
                self.window.status = replace(self.window.status, lan_access=allowed)

                self.window._render()

                self.assertEqual(self.window.lan_row.get_visible(), allowed is not None)
                self.assertEqual(self.window.lan_switch.get_active(), bool(allowed))
        self.executor.submit.assert_not_called()

    def test_lan_switch_changes_the_setting_and_returns_on_failure(self) -> None:
        self.window.status = replace(self.window.status, lan_access=False)
        self.window._render()

        self.window.lan_switch.set_active(True)

        self.executor.submit.assert_called_once_with(
            panel._apply, backend.set_lan_access, True
        )
        self.assertFalse(self.window.lan_switch.get_sensitive())
        self.task.set_exception(backend.WaytailError("Access denied"))
        self.window._finish_action(self.task)
        self.assertFalse(self.window.lan_switch.get_active())
        self.assertTrue(self.window.lan_switch.get_sensitive())

    def test_lan_switch_returns_when_the_waybar_signal_is_bad(self) -> None:
        self.window.status = replace(self.window.status, lan_access=False)
        self.window._render()

        with patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": "abc"}):
            self.window.lan_switch.set_active(True)

        self.executor.submit.assert_not_called()
        self.assertFalse(self.window.lan_switch.get_active())

    def test_expansion_is_forgotten_when_device_disappears(self) -> None:
        status = self.window.status
        self.window.devices_list.get_row_at_index(0).get_child().set_expanded(True)
        self.window.status = replace(status, devices=())
        self.window._render()

        self.window.status = status
        self.window._render()

        self.assertFalse(self.window.devices_list.get_row_at_index(0).get_child().get_expanded())

    def test_direct_stays_usable_when_no_exit_node_is_known(self) -> None:
        self.window.status = replace(self.window.status, active_exit_node=None)
        self.window._render()

        self.assertTrue(self.window.direct_button.has_css_class("active"))
        self.assertTrue(self.window.direct_button.get_sensitive())
        self.window.direct_button.emit("clicked")

        self.executor.submit.assert_called_once_with(panel._apply, backend.clear_exit_node)
        self.assertFalse(self.window.direct_button.get_sensitive())

    def test_refresh_updates_connection_state_and_clears_previous_error(self) -> None:
        self.window._show_error("Previous failure")
        self.window.refresh()
        status = replace(self.window.status, backend_state="Stopped", active_exit_node=None)
        self.task.set_result(status)

        self.window._finish_refresh(self.task)

        self.assertEqual(self.window.connection_button.get_label(), "Connect")
        self.assertFalse(self.window.clear_exit_button.get_sensitive())
        self.assertFalse(self.window.error.get_visible())
        self.assertFalse(self.window.spinner.get_spinning())

    def test_exit_buttons_select_candidates_and_clear_active_groups(self) -> None:
        for index, node in enumerate(self.window.status.exit_nodes):
            with self.subTest(node=node.key), patch.object(self.window, "_run_action") as action:
                self.window.exits_list.get_row_at_index(index).get_child().emit("clicked")

                if node.active:
                    action.assert_called_once_with(panel.clear_exit_node)
                else:
                    action.assert_called_once_with(panel.set_exit_node, node.ip)

    def test_offline_exits_cannot_be_selected_unless_active(self) -> None:
        node = self.window.status.exit_nodes[0]
        self.window._render_exits((
            replace(node, key="offline", online=False, active=False),
            replace(node, key="selected", online=False, active=True),
            replace(node, key="online", online=True, active=False),
        ))

        buttons = [self.window.exits_list.get_row_at_index(i).get_child() for i in range(3)]

        self.assertEqual([button.get_sensitive() for button in buttons], [False, True, True])

    def test_device_details_show_the_connection_path(self) -> None:
        devices = self.window.status.devices
        offline = len(devices) - 1
        for index, label, value in (
            (0, "Connection", "Direct · 192.0.2.2:41641"),
            (offline, "Last seen", "—"),
        ):
            with self.subTest(device=devices[index].hostname):
                details = self.window.devices_list.get_row_at_index(index).get_child().get_child()
                self.assertEqual(details.get_child_at(0, 3).get_text(), label)
                self.assertEqual(details.get_child_at(1, 3).get_text(), value)

    def test_status_dots_stay_round_in_taller_rows(self) -> None:
        self.window.stack.set_transition_type(panel.Gtk.StackTransitionType.NONE)
        for page, rows in (
            ("devices", self.window.devices_list),
            ("exits", self.window.exits_list),
        ):
            with self.subTest(page=page):
                self.window.stack.set_visible_child_name(page)
                width, height = (
                    self.window.measure(orientation, -1)[1]
                    for orientation in (
                        panel.Gtk.Orientation.HORIZONTAL,
                        panel.Gtk.Orientation.VERTICAL,
                    )
                )
                self.window.content.allocate(width, height, -1, None)
                dot = rows.get_row_at_index(0).dot

                self.assertEqual((dot.get_width(), dot.get_height()), (8, 8))

    def test_copy_button_puts_the_device_address_on_the_clipboard(self) -> None:
        device = self.window.status.devices[0]
        details = self.window.devices_list.get_row_at_index(0).get_child().get_child()

        with patch.object(panel.subprocess, "run") as run:
            details.get_child_at(1, 5).emit("clicked")

        run.assert_called_once_with(
            ["/usr/bin/wl-copy", "--", device.ip], check=True, timeout=3
        )
        self.assertFalse(self.window.error.get_visible())

    def test_failed_copy_is_reported_until_one_succeeds(self) -> None:
        for error in (
            FileNotFoundError("wl-copy is missing"),
            subprocess.CalledProcessError(1, "wl-copy"),
            subprocess.TimeoutExpired("wl-copy", 3),
        ):
            with self.subTest(error=error):
                with patch.object(panel.subprocess, "run", side_effect=error):
                    self.window._copy("100.64.0.2")

                self.assertIn("Could not copy the address", self.window.error.get_text())
                self.assertTrue(self.window.error.get_visible())
                with patch.object(panel.subprocess, "run"):
                    self.window._copy("100.64.0.2")

                self.assertFalse(self.window.error.get_visible())

    def test_escape_closes_the_panel(self) -> None:
        controllers = self.window.observe_controllers()
        keys = next(
            controller
            for controller in (controllers.get_item(i) for i in range(controllers.get_n_items()))
            if isinstance(controller, panel.Gtk.EventControllerKey)
        )
        no_modifiers = panel.Gdk.ModifierType(0)

        with patch.object(self.window, "close") as close:
            self.assertFalse(keys.emit("key-pressed", panel.Gdk.KEY_a, 0, no_modifiers))
            close.assert_not_called()

            self.assertTrue(keys.emit("key-pressed", panel.Gdk.KEY_Escape, 0, no_modifiers))

        close.assert_called_once_with()

    def test_escape_clears_the_search_before_closing_the_panel(self) -> None:
        self.window.exit_search.set_text("london")

        with patch.object(self.window, "close") as close:
            self.window.exit_search.emit("stop-search")
            self.assertEqual(self.window.exit_search.get_text(), "")
            close.assert_not_called()

            self.window.exit_search.emit("stop-search")

        close.assert_called_once_with()

    def test_connection_button_uses_latest_connection_state(self) -> None:
        with patch.object(self.window, "_run_action") as action:
            self.window.connection_button.emit("clicked")
            action.assert_called_once_with(panel.disconnect)
            action.reset_mock()
            self.window.status = replace(self.window.status, backend_state="Stopped")

            self.window.connection_button.emit("clicked")

            action.assert_called_once_with(panel.connect)

    def test_filter_is_case_insensitive_and_updates_country_headers(self) -> None:
        search = Mock()
        search.get_text.return_value = "  KINGDOM London  "

        self.window._search_changed(search)

        matching = []
        row = self.window.exits_list.get_row_at_index(0)
        while row is not None:
            if self.window._filter_exit(row):
                matching.append(row)
            row = row.get_next_sibling()
            while row is not None and not isinstance(row, panel.Gtk.ListBoxRow):
                row = row.get_next_sibling()
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].get_header().get_text(), "United Kingdom")

    def test_list_sizes_follow_content_and_respect_monitor_limit(self) -> None:
        self.window.status = replace(self.window.status, active_exit_node=None)
        self.window.height_limit = 405
        self.window._render()
        vertical = panel.Gtk.Orientation.VERTICAL
        width = self.window.measure(panel.Gtk.Orientation.HORIZONTAL, -1)[1]
        small = self.window.measure(vertical, width)[1]
        devices = self.window.status.devices
        many = tuple(replace(devices[0], id=f"device-{i}") for i in range(100))
        self.window.status = replace(self.window.status, devices=many)
        self.window._render()

        large = self.window.measure(vertical, width)[1]

        self.assertGreater(large, small)
        self.assertLessEqual(large, self.window.height_limit)
        self.window.status = replace(self.window.status, devices=devices)
        self.window._render()
        self.assertEqual(self.window.measure(vertical, width)[1], small)

    def test_exit_list_does_not_set_device_page_height(self) -> None:
        self.window.status = replace(self.window.status, active_exit_node=None)
        self.window._render()
        vertical = panel.Gtk.Orientation.VERTICAL
        width = self.window.measure(panel.Gtk.Orientation.HORIZONTAL, -1)[1]
        devices_height = self.window.measure(vertical, width)[1]
        node = self.window.status.exit_nodes[0]
        exits = tuple(replace(node, key=f"exit-{i}") for i in range(100))
        self.window.status = replace(self.window.status, exit_nodes=exits)
        self.window._render()
        self.assertEqual(self.window.measure(vertical, width)[1], devices_height)

        self.window.stack.set_visible_child_name("exits")

        self.assertLessEqual(self.window.measure(vertical, width)[1], self.window.height_limit)
        self.window.stack.set_visible_child_name("devices")
        self.assertEqual(self.window.measure(vertical, width)[1], devices_height)

    @patch("waytail.panel.subprocess.run")
    def test_monitor_selection_uses_focused_output_and_logical_height(self, run) -> None:
        run.return_value = Mock(stdout=json.dumps([
            {"name": "other", "focused": False},
            {"name": "focused", "focused": True},
        ]))
        monitor = Mock()
        monitor.get_connector.return_value = "focused"
        monitor.get_geometry.return_value = Mock(height=540)
        monitors = Mock()
        monitors.get_n_items.return_value = 1
        monitors.get_item.return_value = monitor
        display = Mock()
        display.get_monitors.return_value = monitors
        with patch.object(panel.Gdk.Display, "get_default", return_value=display):
            self.window._move_to_active_monitor()

        panel.Gtk4LayerShell.set_monitor.assert_called_once_with(self.window, monitor)
        self.assertEqual(self.window.height_limit, 405)

    @patch("waytail.panel.subprocess.run")
    def test_monitor_discovery_failure_keeps_panel_usable(self, run) -> None:
        run.side_effect = subprocess.TimeoutExpired("hyprctl", 3)

        self.window._move_to_active_monitor()

        self.assert_controls_enabled()
        panel.Gtk4LayerShell.set_monitor.assert_not_called()
