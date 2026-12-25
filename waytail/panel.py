from __future__ import annotations

import json
import subprocess
import traceback
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

# Must stay ahead of the GTK import: see _layer_shell.
from . import _layer_shell as _layer_shell

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")

from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Gtk4LayerShell

from .backend import (
    Device,
    ExitNode,
    TailnetStatus,
    WaytailError,
    clear_exit_node,
    connect,
    connection_summary,
    disconnect,
    flag,
    format_bytes,
    load_full_status,
    refresh_waybar,
    set_exit_node,
    set_lan_access,
    set_suggested_exit_node,
    waybar_signal,
)
from .recent import recent_exits, remember_exit


RESOURCE_ROOT = Path(__file__).with_name("resources")
# Logical pixels. The panel is also held to three quarters of the monitor.
MAX_PANEL_HEIGHT = 680
MAX_LIST_HEIGHT = 480
RECENT_SECTION = "Recent"
# A shorter list than this is quicker to read than a repeat of its entries.
MIN_EXITS_FOR_RECENT = 10


def _label(text: str = "", css: str | None = None, wrap: bool = False) -> Gtk.Label:
    widget = Gtk.Label(label=text, xalign=0)
    widget.set_wrap(wrap)
    widget.set_selectable(False)
    if css:
        widget.add_css_class(css)
    return widget


def _banner(css: str) -> Gtk.Label:
    banner = _label("", css, True)
    # The window takes its content's natural width, so an unlimited message
    # would widen the whole panel. Below its width, the text fills and wraps.
    banner.set_max_width_chars(50)
    banner.set_visible(False)
    return banner


def _clear(box: Gtk.ListBox) -> None:
    row = box.get_row_at_index(0)
    while row is not None:
        box.remove(row)
        row = box.get_row_at_index(0)


def _rows(box: Gtk.ListBox) -> list[Gtk.ListBoxRow]:
    rows = []
    row = box.get_row_at_index(0)
    while row is not None:
        rows.append(row)
        row = box.get_row_at_index(len(rows))
    return rows


def _status_dot() -> Gtk.Box:
    # Left to fill the row, the dot would stretch into a pill.
    dot = Gtk.Box(valign=Gtk.Align.CENTER)
    dot.add_css_class("status-dot")
    return dot


def _set_status_dot(dot: Gtk.Box, online: bool) -> None:
    dot.remove_css_class("offline" if online else "online")
    dot.add_css_class("online" if online else "offline")


def _os_icon(os_name: str) -> str:
    return {
        "android": "phone-symbolic",
        "ios": "phone-symbolic",
        "windows": "computer-symbolic",
        "macos": "computer-symbolic",
        "linux": "computer-symbolic",
    }.get(os_name.lower(), "network-server-symbolic")


def _apply(operation: Callable[..., None], *args: Any) -> None:
    # Runs on the worker. Signalling Waybar from here, not from the main
    # loop, keeps the bar right when the panel closes before the change
    # lands. _run_action has already checked the signal offset.
    operation(*args)
    refresh_waybar()


def _device_key(device: Device) -> str:
    return device.id or device.ip or device.dns


def _device_details(device: Device) -> tuple[tuple[str, str], ...]:
    return (
        ("OS", device.os or "—"),
        ("DNS", device.dns or "—"),
        ("Addresses", "\n".join(device.ips) or "—"),
        ("Connection" if device.online else "Last seen", connection_summary(device)),
        ("Traffic", f"↓ {format_bytes(device.rx)}   ↑ {format_bytes(device.tx)}"),
    )


# Rows are updated in place while their list keeps the same entries in the
# same order, so a refresh leaves keyboard focus and text selection alone.
class _DeviceRow(Gtk.ListBoxRow):
    def __init__(self, device: Device, copy: Callable[[str], None]) -> None:
        super().__init__()
        self.device = device
        self.add_css_class("device-row")
        self.expander = Gtk.Expander()

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.dot = _status_dot()
        header.append(self.dot)
        self.icon = Gtk.Image()
        header.append(self.icon)
        self.hostname = _label("", "device-name")
        self.hostname.set_hexpand(True)
        header.append(self.hostname)
        self.ip = _label("", "subtle")
        header.append(self.ip)
        self.expander.set_label_widget(header)

        details = Gtk.Grid(column_spacing=12, row_spacing=5)
        details.set_margin_start(28)
        details.set_margin_top(8)
        details.set_margin_bottom(8)
        self.keys: list[Gtk.Label] = []
        self.values: list[Gtk.Label] = []
        for index in range(len(_device_details(device))):
            key = _label("", "detail-key")
            value = _label("", "detail-value", True)
            value.set_selectable(True)
            details.attach(key, 0, index, 1, 1)
            details.attach(value, 1, index, 1, 1)
            self.keys.append(key)
            self.values.append(value)

        self.copy_button = Gtk.Button(label="Copy IP")
        self.copy_button.set_halign(Gtk.Align.START)
        self.copy_button.connect("clicked", lambda _button: copy(self.device.ip))
        details.attach(self.copy_button, 1, len(self.values), 1, 1)
        self.expander.set_child(details)
        self.set_child(self.expander)
        self.update(device)

    @property
    def key(self) -> str:
        return _device_key(self.device)

    def update(self, device: Device) -> None:
        self.device = device
        _set_status_dot(self.dot, device.online)
        self.icon.set_from_icon_name(_os_icon(device.os))
        self.hostname.set_text(device.hostname)
        self.ip.set_text(device.ip)
        details = zip(self.keys, self.values, _device_details(device), strict=True)
        for key, value, (key_text, value_text) in details:
            key.set_text(key_text)
            value.set_text(value_text)
        self.copy_button.set_sensitive(bool(device.ip))


class _ExitRow(Gtk.ListBoxRow):
    def __init__(
        self, section: str, exit_node: ExitNode, select: Callable[[ExitNode], None]
    ) -> None:
        super().__init__()
        self.section = section
        self.exit_node = exit_node
        self.button = Gtk.Button()
        self.button.add_css_class("exit-row")
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.flag = _label("", "flag")
        line.append(self.flag)
        self.city = _label("", "exit-name")
        self.city.set_hexpand(True)
        line.append(self.city)
        self.count = _label("", "subtle")
        line.append(self.count)
        self.dot = _status_dot()
        line.append(self.dot)
        self.check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        line.append(self.check)
        self.button.set_child(line)
        self.button.connect("clicked", lambda _button: select(self.exit_node))
        self.set_child(self.button)
        self.update((section, exit_node))

    @property
    def key(self) -> tuple[str, str]:
        return self.section, self.exit_node.key

    @property
    def search(self) -> str:
        node = self.exit_node
        return f"{node.country} {node.city} {node.hostname}".casefold()

    def update(self, entry: tuple[str, ExitNode]) -> None:
        self.section, exit_node = entry
        self.exit_node = exit_node
        self.button.set_sensitive(exit_node.online or exit_node.active)
        if exit_node.active:
            self.button.add_css_class("active")
        else:
            self.button.remove_css_class("active")
        country_flag = flag(exit_node.country_code)
        self.flag.set_text(country_flag)
        self.flag.set_visible(bool(country_flag))
        # Outside its country's section, a city needs the country named.
        recent = self.section == RECENT_SECTION
        self.city.set_text(exit_node.label if recent else exit_node.city or exit_node.hostname)
        self.count.set_text(f"{exit_node.count} servers")
        self.count.set_visible(exit_node.count > 1)
        _set_status_dot(self.dot, exit_node.online)
        self.check.set_visible(exit_node.active)


def _update_rows(
    box: Gtk.ListBox,
    row_type: type[_DeviceRow | _ExitRow],
    items: tuple[Any, ...],
    key: Callable[[Any], str | tuple[str, str]],
) -> bool:
    # Updates the rows in place if they show the same entries in the same order.
    rows = _rows(box)
    if not items or len(rows) != len(items):
        return False
    for row, item in zip(rows, items, strict=True):
        if not isinstance(row, row_type) or row.key != key(item):
            return False
    for row, item in zip(rows, items, strict=True):
        row.update(item)
    return True


class WaytailWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Gtk.Application, executor: ThreadPoolExecutor) -> None:
        super().__init__(application=application)
        self.executor = executor
        self.status: TailnetStatus | None = None
        self.busy = False
        # A failed action's message outlives the background refresh, which
        # would otherwise clear it within seconds.
        self.action_failed = False
        self.held_focus: Gtk.Widget | None = None
        self.search_text = ""
        # Read once, so rows don't move under the pointer after each choice.
        self.recent = recent_exits()
        self.height_limit = MAX_PANEL_HEIGHT
        self.set_title("Waytail")
        self.add_css_class("waytail")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_size_request(540, -1)

        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_namespace(self, "waytail")
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.RIGHT, True)
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.TOP, 6)
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.RIGHT, 8)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.ON_DEMAND)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.content.add_css_class("panel")
        self.set_child(self.content)

        self._build_header()
        self._build_exit_strip()
        self._build_pages()

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        GLib.timeout_add_seconds(30, self._scheduled_refresh)

    def _build_header(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header.add_css_class("header")

        icon_file = Gio.File.new_for_path(str(RESOURCE_ROOT / "tailscale-symbolic.svg"))
        icon = Gio.FileIcon.new(icon_file)
        picture = Gtk.Image.new_from_gicon(icon)
        picture.set_pixel_size(28)
        header.append(picture)

        identity = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        identity.set_hexpand(True)
        self.hostname = _label("Waytail", "heading")
        self.connection = _label("Loading…", "subtle")
        identity.append(self.hostname)
        identity.append(self.connection)
        header.append(identity)

        self.spinner = Gtk.Spinner()
        header.append(self.spinner)

        self.refresh_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self.refresh_button.set_tooltip_text("Refresh")
        self.refresh_button.connect("clicked", self._refresh_clicked)
        header.append(self.refresh_button)

        self.connection_button = Gtk.Button(label="Connect")
        self.connection_button.add_css_class("suggested-action")
        self.connection_button.connect("clicked", self._toggle_connection)
        header.append(self.connection_button)

        close_button = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_button.set_tooltip_text("Close")
        close_button.connect("clicked", lambda _button: self.close())
        header.append(close_button)

        self.content.append(header)
        self.error = _banner("error")
        self.content.append(self.error)
        self.health = _banner("warning")
        self.content.append(self.health)

    def _build_exit_strip(self) -> None:
        self.exit_revealer = Gtk.Revealer()
        self.exit_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.exit_revealer.connect(
            "notify::child-revealed", lambda *_args: self._resize_lists()
        )
        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        strip.add_css_class("active-exit")
        self.exit_strip = strip
        self.active_exit_label = _label()
        self.active_exit_label.set_hexpand(True)
        strip.append(self.active_exit_label)
        self.clear_exit_button = Gtk.Button(label="Disable")
        self.clear_exit_button.connect(
            "clicked", lambda _button: self._run_action(clear_exit_node)
        )
        strip.append(self.clear_exit_button)
        self.exit_revealer.set_child(strip)
        self.content.append(self.exit_revealer)

    def _build_pages(self) -> None:
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_vhomogeneous(False)
        self.stack.set_interpolate_size(True)
        self.stack.set_vexpand(True)

        self.devices_list = Gtk.ListBox()
        self.devices_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.devices_list.add_css_class("content-list")
        devices_scroll = Gtk.ScrolledWindow()
        devices_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        devices_scroll.set_propagate_natural_height(True)
        devices_scroll.set_max_content_height(MAX_LIST_HEIGHT)
        devices_scroll.set_child(self.devices_list)
        self.devices_page = devices_scroll
        self.stack.add_titled(devices_scroll, "devices", "Devices")

        exits_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.exit_search = Gtk.SearchEntry(placeholder_text="Filter by country or city…")
        self.exit_search.connect("search-changed", self._search_changed)
        self.exit_search.connect("stop-search", self._stop_search)
        exits_box.append(self.exit_search)

        choices = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=8, homogeneous=True
        )
        self.best_button = Gtk.Button(label="Best available")
        self.best_button.set_tooltip_text("Use the exit node Tailscale suggests")
        self.best_button.connect(
            "clicked", lambda _button: self._run_action(set_suggested_exit_node)
        )
        choices.append(self.best_button)
        self.direct_button = Gtk.Button(label="Direct (no exit node)")
        self.direct_button.add_css_class("direct")
        self.direct_button.connect(
            "clicked", lambda _button: self._run_action(clear_exit_node)
        )
        choices.append(self.direct_button)
        exits_box.append(choices)
        exits_box.append(self._build_lan_row())

        self.exits_list = Gtk.ListBox()
        self.exits_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.exits_list.add_css_class("content-list")
        self.exits_list.set_filter_func(self._filter_exit)
        self.exits_list.set_header_func(self._header_exit)
        exits_scroll = Gtk.ScrolledWindow()
        exits_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        exits_scroll.set_propagate_natural_height(True)
        exits_scroll.set_max_content_height(MAX_LIST_HEIGHT)
        exits_scroll.set_vexpand(True)
        exits_scroll.set_child(self.exits_list)
        self.exits_scroll = exits_scroll
        exits_box.append(exits_scroll)
        self.exits_page = exits_box
        self.stack.add_titled(exits_box, "exits", "Exit nodes")

        switcher = Gtk.StackSwitcher(stack=self.stack)
        switcher.set_halign(Gtk.Align.CENTER)
        self.content.append(switcher)
        self.content.append(self.stack)

    def _build_lan_row(self) -> Gtk.Box:
        self.lan_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.lan_row.set_tooltip_text(
            "Reach printers, NAS boxes and other local devices while an exit node is on"
        )
        name = _label("Local network access")
        name.set_hexpand(True)
        self.lan_row.append(name)
        self.lan_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.lan_handler = self.lan_switch.connect("notify::active", self._toggle_lan)
        self.lan_row.append(self.lan_switch)
        self.lan_row.set_visible(False)
        return self.lan_row

    def present_panel(self) -> None:
        self._move_to_active_monitor()
        self.present()
        self.refresh()

    def _move_to_active_monitor(self) -> None:
        try:
            result = subprocess.run(
                ["/usr/bin/hyprctl", "-j", "monitors"],
                check=True,
                capture_output=True,
                text=True,
                timeout=3,
            )
            raw_monitors = json.loads(result.stdout)
            if not isinstance(raw_monitors, list):
                return
            monitors = [
                monitor
                for monitor in raw_monitors
                if isinstance(monitor, dict) and isinstance(monitor.get("name"), str)
            ]
            if not monitors:
                return
            connector = next(
                (monitor["name"] for monitor in monitors if monitor.get("focused")),
                monitors[0]["name"],
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        display_monitors = display.get_monitors()
        for index in range(display_monitors.get_n_items()):
            monitor = display_monitors.get_item(index)
            if monitor.get_connector() == connector:
                Gtk4LayerShell.set_monitor(self, monitor)
                self.height_limit = min(MAX_PANEL_HEIGHT, monitor.get_geometry().height * 3 // 4)
                self._resize_lists()
                return

    def _resize_lists(self) -> None:
        width = max(self.get_width(), self.content.measure(Gtk.Orientation.HORIZONTAL, -1)[0])
        vertical = Gtk.Orientation.VERTICAL
        chrome = (
            self.content.measure(vertical, width)[1]
            - self.stack.measure(vertical, width)[1]
        )
        for page, scroll in (
            (self.devices_page, self.devices_page),
            (self.exits_page, self.exits_scroll),
        ):
            controls = page.measure(vertical, width)[1] - scroll.measure(vertical, width)[1]
            height = max(1, min(MAX_LIST_HEIGHT, self.height_limit - chrome - controls))
            scroll.set_max_content_height(height)

    def do_css_changed(self, change: Gtk.CssStyleChange) -> None:
        Gtk.ApplicationWindow.do_css_changed(self, change)
        if self.get_child() is not None:
            # Recalculate the height cap after GTK applies theme or font changes.
            GLib.idle_add(self._resize_lists)

    def refresh(self) -> None:
        # A closed window has left its application, and the application's
        # executor stops taking work once it shuts down.
        if self.busy or self.get_application() is None:
            return
        self._set_busy(True)
        future = self.executor.submit(load_full_status)
        future.add_done_callback(lambda task: GLib.idle_add(self._finish_refresh, task))

    def _refresh_clicked(self, _button: Gtk.Button) -> None:
        self.action_failed = False
        self.refresh()

    def _finish_refresh(self, future: Future[TailnetStatus]) -> bool:
        self._set_busy(False)
        try:
            self.status = future.result()
        except Exception as error:
            # With no earlier status, the subtitle would stay on "Loading…".
            if self.status is None:
                self.connection.set_text("Status unavailable")
            self._show_failure(error)
            return GLib.SOURCE_REMOVE
        if not self.action_failed:
            self._show_error("")
        self._render()
        return GLib.SOURCE_REMOVE

    def _render(self) -> None:
        if self.status is None:
            return
        status = self.status
        self.hostname.set_text(status.self_node.hostname or "Waytail")
        if status.running:
            connection = "Connected"
            if status.self_node.ip:
                connection += f" · {status.self_node.ip}"
        else:
            connection = status.backend_state
        self.connection.set_text(connection)
        self.connection_button.set_label("Disconnect" if status.running else "Connect")
        # While disconnected, health only repeats that Tailscale is stopped.
        health = status.health if status.running else ()
        self.health.set_text("\n".join(health))
        self.health.set_visible(bool(health))

        active = status.active_exit_node
        self.exit_revealer.set_reveal_child(active is not None)
        if active:
            # A node that has left the tailnet can't be chosen again, so it
            # shouldn't take a place in the list.
            if active.online:
                remember_exit(active.key)
            state = "Exit node" if active.online else "Exit node offline"
            prefix = flag(active.country_code)
            self.active_exit_label.set_text(
                f"{prefix}  {state} · {active.label}" if prefix else f"{state} · {active.label}"
            )
            if active.online:
                self.exit_strip.remove_css_class("offline")
            else:
                self.exit_strip.add_css_class("offline")
        if active is None:
            self.direct_button.add_css_class("active")
        else:
            self.direct_button.remove_css_class("active")

        self._render_lan()
        self._render_devices(status.devices)
        self._render_exits(status.exit_nodes)
        page = self.stack.get_page(self.devices_page)
        page.set_title(f"Devices ({len(status.devices)})")
        self._update_controls()
        self._resize_lists()

    def _render_lan(self) -> None:
        # Also puts the switch back when a change it asked for fails: GTK
        # moves it on the click.
        allowed = self.status.lan_access if self.status is not None else None
        self.lan_row.set_visible(allowed is not None)
        with self.lan_switch.handler_block(self.lan_handler):
            self.lan_switch.set_active(bool(allowed))

    def _render_devices(self, devices: tuple[Device, ...]) -> None:
        if _update_rows(self.devices_list, _DeviceRow, devices, _device_key):
            return
        expanded = {
            row.key
            for row in _rows(self.devices_list)
            if isinstance(row, _DeviceRow) and row.key and row.expander.get_expanded()
        }
        _clear(self.devices_list)
        if not devices:
            row = Gtk.ListBoxRow()
            row.set_child(_label("No devices", "empty"))
            self.devices_list.append(row)
            return
        for device in devices:
            row = _DeviceRow(device, self._copy)
            row.expander.set_expanded(row.key in expanded)
            self.devices_list.append(row)

    def _recent_nodes(self, exits: tuple[ExitNode, ...]) -> list[ExitNode]:
        if len(exits) < MIN_EXITS_FOR_RECENT:
            return []
        nodes = {node.key: node for node in exits}
        return [nodes[key] for key in self.recent if key in nodes]

    def _render_exits(self, exits: tuple[ExitNode, ...]) -> None:
        entries = (
            *((RECENT_SECTION, node) for node in self._recent_nodes(exits)),
            *((node.country, node) for node in exits),
        )
        if not _update_rows(
            self.exits_list, _ExitRow, entries, lambda entry: (entry[0], entry[1].key)
        ):
            _clear(self.exits_list)
            for section, exit_node in entries:
                self.exits_list.append(_ExitRow(section, exit_node, self._select_exit))
        self.exits_list.invalidate_filter()
        self.exits_list.invalidate_headers()

    def _select_exit(self, exit_node: ExitNode) -> None:
        if exit_node.active:
            self._run_action(clear_exit_node)
        else:
            self._run_action(set_exit_node, exit_node.ip)

    def _run_action(self, operation: Callable[..., None], *args: Any) -> None:
        if self.busy:
            return
        try:
            # Reject a bad signal offset before changing anything.
            waybar_signal()
        except WaytailError as error:
            self._render_lan()
            self._show_error(str(error), action=True)
            return
        self.action_failed = False
        self._set_busy(True)
        future = self.executor.submit(_apply, operation, *args)
        future.add_done_callback(lambda task: GLib.idle_add(self._finish_action, task))

    def _finish_action(self, future: Future[None]) -> bool:
        self._set_busy(False)
        try:
            future.result()
        except Exception as error:
            self._render_lan()
            self._show_failure(error, action=True)
            return GLib.SOURCE_REMOVE
        self.refresh()
        return GLib.SOURCE_REMOVE

    def _set_busy(self, busy: bool) -> None:
        # Controls go insensitive while busy, which takes the keyboard focus
        # from any of them that held it. It goes back once they're usable.
        if busy:
            self.held_focus = self.get_focus()
        self.busy = busy
        self._update_controls()
        if busy:
            return
        focus, self.held_focus = self.held_focus, None
        if focus is not None and self.get_focus() is None and focus.get_root() is self:
            focus.grab_focus()

    def _update_controls(self) -> None:
        if self.busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        self.connection_button.set_sensitive(not self.busy)
        self.refresh_button.set_sensitive(not self.busy)
        self.exits_list.set_sensitive(not self.busy)
        self.lan_switch.set_sensitive(not self.busy)
        available = self.status is not None and any(node.online for node in self.status.exit_nodes)
        self.best_button.set_sensitive(available and not self.busy)
        active = self.status is not None and self.status.active_exit_node is not None
        self.clear_exit_button.set_sensitive(active and not self.busy)
        # Usable even when no exit node is known: clearing one that Waytail
        # can't see is what brings the internet back.
        self.direct_button.set_sensitive(self.status is not None and not self.busy)

    def _toggle_lan(self, switch: Gtk.Switch, _property: GObject.ParamSpec) -> None:
        self._run_action(set_lan_access, switch.get_active())

    def _toggle_connection(self, _button: Gtk.Button) -> None:
        if self.status and self.status.running:
            self._run_action(disconnect)
        else:
            self._run_action(connect)

    def _copy(self, value: str) -> None:
        # A Wayland selection goes with the process that owns it, so GTK's own
        # clipboard would empty when the panel closes. wl-copy leaves a process
        # behind to serve it, which also holds any pipe open: don't capture.
        try:
            subprocess.run(["/usr/bin/wl-copy", "--", value], check=True, timeout=3)
        except (OSError, subprocess.SubprocessError) as error:
            self._show_error(f"Could not copy the address: {error}", action=True)
            return
        if self.action_failed:
            self._show_error("")

    def _search_changed(self, search: Gtk.SearchEntry) -> None:
        self.search_text = search.get_text().strip().casefold()
        self.exits_list.invalidate_filter()
        self.exits_list.invalidate_headers()

    def _stop_search(self, search: Gtk.SearchEntry) -> None:
        # The entry takes Escape for itself, so _on_key never sees it.
        if search.get_text():
            search.set_text("")
        else:
            self.close()

    def _filter_exit(self, row: _ExitRow) -> bool:
        if not self.search_text:
            return True
        # Search the full list only, so a recent match isn't shown twice.
        return row.section != RECENT_SECTION and self.search_text in row.search

    def _header_exit(self, row: _ExitRow, before: _ExitRow | None) -> None:
        previous_section = before.section if before is not None else None
        if row.section == previous_section:
            row.set_header(None)
            return
        header = _label(row.section, "country")
        row.set_header(header)

    def _show_failure(self, error: Exception, action: bool = False) -> None:
        # Only WaytailError is an expected failure. Anything else is a bug,
        # and the banner alone would not say where it came from.
        if not isinstance(error, WaytailError):
            traceback.print_exception(error)
        # A background refresh that fails doesn't hide a failed action.
        if action or not self.action_failed:
            self._show_error(str(error), action)

    def _show_error(self, message: str, action: bool = False) -> None:
        self.action_failed = action
        self.error.set_text(message)
        self.error.set_visible(bool(message))
        self._resize_lists()

    def _scheduled_refresh(self) -> bool:
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def _on_key(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False


class WaytailApplication(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id="com.stackrot.waytail",
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.window: WaytailWindow | None = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="waytail")

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        for filename, priority in (
            ("fallback.css", Gtk.STYLE_PROVIDER_PRIORITY_FALLBACK),
            ("style.css", Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION),
        ):
            provider = Gtk.CssProvider()
            provider.load_from_path(str(RESOURCE_ROOT / filename))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider, priority
            )

    def do_activate(self) -> None:
        if self.window is None:
            self.window = WaytailWindow(self, self.executor)
            self.window.present_panel()
        else:
            # Closing destroys the window and ends the run, so a second
            # activation only ever finds an open panel to toggle off.
            self.window.close()

    def do_shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)
        Gtk.Application.do_shutdown(self)


def run_panel() -> int:
    # init_check() also succeeds once GTK has already failed to open a display.
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        raise WaytailError("No display is available. The panel needs a running Hyprland session.")
    return WaytailApplication().run([])
