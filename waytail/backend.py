from __future__ import annotations

import html
import json
import os
import re
import signal
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class WaytailError(RuntimeError):
    pass


# Waybar hides a custom module whose text is empty. The icon is a CSS
# background, so a zero-width space keeps the module on the bar.
_WAYBAR_ANCHOR = "\u200b"
_LAN_SETTING = "exit-node-allow-lan-access"


@dataclass(frozen=True, slots=True)
class SelfNode:
    hostname: str
    ip: str
    ips: tuple[str, ...]
    os: str
    online: bool
    dns: str


@dataclass(frozen=True, slots=True)
class Device:
    id: str
    hostname: str
    dns: str
    ip: str
    ips: tuple[str, ...]
    os: str
    online: bool
    # Tailscale has sent it something in the last couple of minutes.
    active: bool
    cur_addr: str
    relay: str
    peer_relay: str
    rx: int
    tx: int
    last_handshake: str
    last_seen: str


@dataclass(frozen=True, slots=True)
class ExitNode:
    key: str
    country: str
    country_code: str
    city: str
    hostname: str
    ip: str
    online: bool
    count: int
    priority: int
    active: bool

    @property
    def label(self) -> str:
        if self.city and self.country:
            return f"{self.city}, {self.country}"
        return self.hostname or self.ip


@dataclass(frozen=True, slots=True)
class TailnetStatus:
    backend_state: str
    self_node: SelfNode
    devices: tuple[Device, ...]
    exit_nodes: tuple[ExitNode, ...]
    active_exit_node: ExitNode | None
    health: tuple[str, ...]
    # None when it hasn't been read: see load_full_status.
    lan_access: bool | None = None

    @property
    def running(self) -> bool:
        return self.backend_state == "Running"


def _text(value: Any) -> str:
    return str(value or "").strip()


def _texts(values: Any) -> tuple[str, ...]:
    if not isinstance(values, list):
        return ()
    return tuple(text for item in values if (text := _text(item)))


def _ips(node: dict[str, Any]) -> tuple[str, ...]:
    return _texts(node.get("TailscaleIPs"))


def _first_ip(node: dict[str, Any]) -> str:
    ips = _ips(node)
    return ips[0] if ips else ""


def _integer(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def clean_name(hostname: Any, dns_name: Any) -> str:
    host = _text(hostname)
    if host and host.lower() != "localhost":
        return host
    dns = _text(dns_name).rstrip(".")
    return dns.split(".", 1)[0] if dns else host or "(unknown)"


def flag(country_code: str) -> str:
    code = country_code.upper()
    if len(code) != 2 or not code.isascii() or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(char) - ord("A")) for char in code)


def format_bytes(value: int) -> str:
    amount = float(value or 0)
    if amount < 1024:
        return f"{int(amount)} B"
    for unit in ("KiB", "MiB", "GiB"):
        amount /= 1024
        if amount < 1024:
            return f"{amount:.1f} {unit}"
    return f"{amount / 1024:.1f} TiB"


def relative_time(value: str) -> str:
    if not value:
        return "—"
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return "—"
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    if stamp.year < 2000:
        return "never"
    seconds = max(0, int((datetime.now(UTC) - stamp).total_seconds()))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def connection_summary(device: Device) -> str:
    if not device.online:
        return relative_time(device.last_seen)
    # An idle device still reports its home DERP region as its relay.
    if device.active and device.cur_addr:
        return f"Direct · {device.cur_addr}"
    if device.active and device.peer_relay:
        return f"Peer relay · {device.peer_relay}"
    if device.active and device.relay:
        return f"DERP relay · {device.relay}"
    handshake = relative_time(device.last_handshake)
    return "Idle" if handshake in ("—", "never") else f"Idle · {handshake}"


def run_tailscale(*args: str, timeout: int = 30) -> str:
    try:
        result = subprocess.run(
            ["/usr/bin/tailscale", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        output = error.stderr or error.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        message = f"Tailscale command timed out after {timeout} seconds."
        if output.strip():
            message += f"\n{output.strip()}"
        raise WaytailError(message) from error
    except OSError as error:
        raise WaytailError(str(error)) from error
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "tailscale command failed"
        raise WaytailError(message)
    return result.stdout


def _device(raw_peer: dict[str, Any]) -> Device:
    return Device(
        id=_text(raw_peer.get("ID")),
        hostname=clean_name(raw_peer.get("HostName"), raw_peer.get("DNSName")),
        dns=_text(raw_peer.get("DNSName")).rstrip("."),
        ip=_first_ip(raw_peer),
        ips=_ips(raw_peer),
        os=_text(raw_peer.get("OS")),
        online=bool(raw_peer.get("Online")),
        active=bool(raw_peer.get("Active")),
        cur_addr=_text(raw_peer.get("CurAddr")),
        relay=_text(raw_peer.get("Relay")),
        peer_relay=_text(raw_peer.get("PeerRelay")),
        rx=_integer(raw_peer.get("RxBytes")),
        tx=_integer(raw_peer.get("TxBytes")),
        last_handshake=_text(raw_peer.get("LastHandshake")),
        last_seen=_text(raw_peer.get("LastSeen")),
    )


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _status_data() -> dict[str, Any]:
    try:
        data = json.loads(run_tailscale("status", "--json"))
    except json.JSONDecodeError as error:
        raise WaytailError(f"Invalid Tailscale status: {error}") from error
    if not isinstance(data, dict):
        raise WaytailError("Invalid Tailscale status: expected a JSON object")
    return data


def _self_node(raw_self: dict[str, Any]) -> SelfNode:
    return SelfNode(
        hostname=clean_name(raw_self.get("HostName"), raw_self.get("DNSName")),
        ip=_first_ip(raw_self),
        ips=_ips(raw_self),
        os=_text(raw_self.get("OS")),
        online=bool(raw_self.get("Online")),
        dns=_text(raw_self.get("DNSName")).rstrip("."),
    )


def _is_selected_exit(raw_peer: dict[str, Any], exit_id: str) -> bool:
    # ExitNodeStatus, when present, overrides the peers' own ExitNode flags.
    if exit_id:
        return _text(raw_peer.get("ID")) == exit_id
    return bool(raw_peer.get("ExitNode"))


def _exit_node(raw_peer: dict[str, Any], location: dict[str, Any], active: bool) -> ExitNode:
    country_code = _text(location.get("CountryCode"))
    country = _text(location.get("Country")) or "Tailnet"
    city = re.sub(r", [A-Z]{2}$", "", _text(location.get("City")))
    ip = _first_ip(raw_peer)
    # Provider servers share a key per city; everything else stands alone.
    key = (
        f"{country_code}|{country}|{city}"
        if location and city
        else f"peer|{_text(raw_peer.get('ID')) or ip}"
    )
    return ExitNode(
        key=key,
        country=country,
        country_code=country_code,
        city=city,
        hostname=clean_name(raw_peer.get("HostName"), raw_peer.get("DNSName")),
        ip=ip,
        online=bool(raw_peer.get("Online")),
        count=1,
        priority=_integer(location.get("Priority"), -1),
        active=active,
    )


def _exit_group(servers: list[ExitNode]) -> ExitNode:
    # The group connects through its best server: online first, then the
    # highest priority, keeping the earliest on a tie.
    best = max(servers, key=lambda server: (server.online, server.priority))
    return replace(
        servers[0],
        hostname=best.hostname,
        ip=best.ip,
        online=best.online,
        count=len(servers),
        priority=best.priority,
        active=any(server.active for server in servers),
    )


def _exit_preference() -> str:
    # Tailscale keeps blocking internet traffic for a selected exit node that
    # has left the tailnet, but its status no longer mentions the node. Only
    # the preferences still name it, by ID or by an address not yet resolved.
    try:
        prefs = _mapping(json.loads(run_tailscale("debug", "prefs")))
    except (WaytailError, json.JSONDecodeError):
        return ""
    return _text(prefs.get("ExitNodeID")) or _text(prefs.get("ExitNodeIP"))


def _unlisted_exit(raw_exit: dict[str, Any], exit_id: str) -> ExitNode:
    ip = _first_ip(raw_exit).split("/", 1)[0]
    return ExitNode(
        key=f"peer|{exit_id}",
        country="Tailnet",
        country_code="",
        city="",
        hostname=ip or exit_id,
        ip=ip,
        # Nothing can route through a node that isn't a peer, although
        # ExitNodeStatus can still call it online just after its removal.
        online=False,
        count=1,
        priority=-1,
        active=True,
    )


def load_status() -> TailnetStatus:
    data = _status_data()
    backend_state = _text(data.get("BackendState")) or "Unknown"
    raw_exit = _mapping(data.get("ExitNodeStatus"))
    exit_id = _text(raw_exit.get("ID"))
    devices: list[Device] = []
    groups: dict[str, list[ExitNode]] = {}
    active_exit: ExitNode | None = None

    for raw_peer in _mapping(data.get("Peer")).values():
        if not isinstance(raw_peer, dict):
            continue
        # Someone else's device, listed only because a node here is shared
        # with its owner. Tailscale's own status command hides these too.
        if raw_peer.get("ShareeNode"):
            continue
        active = _is_selected_exit(raw_peer, exit_id)
        exit_option = bool(raw_peer.get("ExitNodeOption"))
        location = _mapping(raw_peer.get("Location"))
        if not exit_option or not location:
            devices.append(_device(raw_peer))
        if not exit_option and not active:
            continue
        node = _exit_node(raw_peer, location, active)
        if active:
            active_exit = node
        groups.setdefault(node.key, []).append(node)

    devices.sort(key=lambda device: (not device.online, device.hostname.casefold()))
    exit_nodes = [_exit_group(servers) for servers in groups.values()]
    if active_exit is None and not exit_id and backend_state == "Running":
        exit_id = _exit_preference()
    if active_exit is None and exit_id:
        active_exit = _unlisted_exit(raw_exit, exit_id)
        exit_nodes.append(active_exit)
    exit_nodes.sort(key=lambda node: (node.country.casefold(), node.city.casefold()))

    return TailnetStatus(
        backend_state=backend_state,
        self_node=_self_node(_mapping(data.get("Self"))),
        devices=tuple(devices),
        exit_nodes=tuple(exit_nodes),
        active_exit_node=active_exit,
        health=_texts(data.get("Health")),
    )


def _lan_access() -> bool | None:
    # Older Tailscale versions have no "get" command. Everything else works
    # there, so the setting is left unknown rather than failing the status.
    try:
        settings = json.loads(run_tailscale("get", "--json", _LAN_SETTING))
    except (WaytailError, json.JSONDecodeError):
        return None
    value = _mapping(settings).get(_LAN_SETTING)
    return value if isinstance(value, bool) else None


def load_full_status() -> TailnetStatus:
    # Only the panel shows the setting, so the Waybar poll skips this command.
    return replace(load_status(), lan_access=_lan_access())


def waybar_payload() -> dict[str, Any]:
    try:
        status = load_status()
    except WaytailError as error:
        return {
            "text": _WAYBAR_ANCHOR,
            "tooltip": f"<b>Waytail</b>\n{html.escape(str(error))}",
            "class": ["error", "disconnected"],
            "alt": "error",
        }

    online = sum(device.online for device in status.devices)
    classes = ["connected" if status.running else "disconnected"]
    lines = ["<b>Waytail</b>"]
    if status.running:
        connection = "Connected"
        if status.self_node.ip:
            connection += f" · {html.escape(status.self_node.ip)}"
        lines.append(connection)
        lines.append(f"{online}/{len(status.devices)} devices online")
        exit_node = status.active_exit_node
        if exit_node:
            classes.append("exit-node")
            line = f"Exit node · {html.escape(exit_node.label)}"
            if not exit_node.online:
                # It stays selected, so the bar must not look healthy.
                classes.append("exit-node-offline")
                line += " (offline)"
            lines.append(line)
        # While disconnected, health only repeats that Tailscale is stopped.
        lines.extend(f"⚠ {html.escape(message)}" for message in status.health)
    else:
        lines.append(f"Disconnected · {html.escape(status.backend_state)}")

    return {
        "text": _WAYBAR_ANCHOR,
        "tooltip": "\n".join(lines),
        "class": classes,
        "alt": classes[-1],
    }


def connect() -> None:
    state = load_status().backend_state
    if state == "NeedsLogin":
        raise WaytailError(
            'Sign-in required: run "tailscale up" in a terminal, then refresh Waytail.'
        )
    if state == "NeedsMachineAuth":
        raise WaytailError(
            "Device approval required: contact your tailnet administrator, then refresh Waytail."
        )
    run_tailscale("up", timeout=120)


def disconnect() -> None:
    run_tailscale("down", timeout=60)


def set_exit_node(ip: str) -> None:
    # An empty --exit-node= is how Tailscale clears the exit node.
    if not ip.strip():
        raise WaytailError("An exit node address is required.")
    run_tailscale("set", f"--exit-node={ip}", timeout=60)


def set_suggested_exit_node() -> None:
    output = run_tailscale("exit-node", "suggest")
    match = re.search(r"^Suggested exit node: (\S+)", output, re.MULTILINE)
    if match is None:
        # With nothing to suggest, Tailscale says so and still exits 0.
        raise WaytailError(output.strip() or "Tailscale has no exit node to suggest.")
    set_exit_node(match[1])


def clear_exit_node() -> None:
    run_tailscale("set", "--exit-node=", timeout=60)


def set_lan_access(allowed: bool) -> None:
    run_tailscale("set", f"--{_LAN_SETTING}={str(allowed).lower()}", timeout=60)


def waybar_signal() -> int:
    raw_offset = os.environ.get("WAYTAIL_WAYBAR_SIGNAL", "8")
    try:
        offset = int(raw_offset)
    except ValueError as error:
        raise WaytailError("WAYTAIL_WAYBAR_SIGNAL must be an integer") from error
    maximum = int(signal.SIGRTMAX) - int(signal.SIGRTMIN)
    # Waybar leaves SIGRTMIN itself unhandled, so offset 0 would kill it.
    if not 1 <= offset <= maximum:
        raise WaytailError(f"WAYTAIL_WAYBAR_SIGNAL must be between 1 and {maximum}")
    return int(signal.SIGRTMIN) + offset


def _waybar_pids(proc_root: Path = Path("/proc")) -> tuple[int, ...]:
    try:
        entries = tuple(proc_root.iterdir())
    except OSError:
        return ()
    user_id = os.getuid()
    pids: list[int] = []
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != user_id:
                continue
            if (entry / "comm").read_bytes().strip() != b"waybar":
                continue
        except OSError:
            continue
        pids.append(int(entry.name))
    return tuple(pids)


def refresh_waybar() -> int:
    signal_number = waybar_signal()
    signalled = 0
    for pid in _waybar_pids():
        try:
            os.kill(pid, signal_number)
        except OSError:
            continue
        signalled += 1
    return signalled
