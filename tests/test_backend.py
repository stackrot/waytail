from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from waytail import backend


def status_data() -> dict[str, object]:
    return {
        "BackendState": "Running",
        "Self": {
            "HostName": "desktop",
            "DNSName": "desktop.example.ts.net.",
            "TailscaleIPs": ["100.64.0.1", "fd7a:115c:a1e0::1"],
            "OS": "linux",
            "Online": True,
        },
        "Peer": {
            "device": {
                "ID": "device",
                "HostName": "laptop",
                "DNSName": "laptop.example.ts.net.",
                "TailscaleIPs": ["100.64.0.2"],
                "OS": "linux",
                "Online": True,
                "Active": True,
                "CurAddr": "192.0.2.2:41641",
                "Relay": "lhr",
                "RxBytes": 2048,
                "TxBytes": 1024,
                "LastHandshake": "2026-08-02T18:00:00Z",
            },
            "tailnet-exit": {
                "ID": "tailnet-exit",
                "HostName": "server",
                "DNSName": "server.example.ts.net.",
                "TailscaleIPs": ["100.64.0.3"],
                "OS": "linux",
                "Online": True,
                "ExitNodeOption": True,
            },
            "located-device": {
                "ID": "located-device",
                "HostName": "located",
                "TailscaleIPs": "invalid",
                "OS": "linux",
                "Online": False,
                "Location": {"Country": "United Kingdom"},
            },
            "london-a": {
                "ID": "london-a",
                "HostName": "london-a",
                "TailscaleIPs": ["100.64.0.4"],
                "Online": True,
                "ExitNodeOption": True,
                "ExitNode": True,
                "Location": {
                    "Country": "United Kingdom",
                    "CountryCode": "GB",
                    "City": "London, GB",
                    "Priority": 0,
                },
            },
            "london-b": {
                "ID": "london-b",
                "HostName": "london-b",
                "TailscaleIPs": ["100.64.0.5"],
                "Online": True,
                "ExitNodeOption": True,
                "Location": {
                    "Country": "United Kingdom",
                    "CountryCode": "GB",
                    "City": "London, GB",
                    "Priority": 1,
                },
            },
            "edinburgh": {
                "ID": "edinburgh",
                "HostName": "edinburgh",
                "TailscaleIPs": ["100.64.0.6"],
                "Online": True,
                "ExitNodeOption": True,
                "Location": {
                    "Country": "United Kingdom",
                    "CountryCode": "GB",
                    "City": "Edinburgh, GB",
                    "Priority": 0,
                },
            },
        },
    }


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 8, 2, 18, 0, 0, tzinfo=tz)


class StatusTests(unittest.TestCase):
    @patch("waytail.backend.run_tailscale", return_value="{broken")
    def test_invalid_json_reports_a_status_error(self, _run) -> None:
        with self.assertRaisesRegex(backend.WaytailError, "Invalid Tailscale status"):
            backend.load_status()

    @patch("waytail.backend.run_tailscale")
    def test_malformed_optional_fields_do_not_break_status(self, run) -> None:
        for data in (
            {"Self": [], "Peer": ["bad"]},
            {"Self": "bad", "Peer": {"bad": None}, "ExitNodeStatus": "bad", "Health": "bad"},
        ):
            with self.subTest(data=data):
                run.return_value = json.dumps(data)
                status = backend.load_status()
                self.assertEqual(status.backend_state, "Unknown")
                self.assertEqual(status.devices, ())
                self.assertEqual(status.self_node.ips, ())
                self.assertEqual(status.health, ())

    @patch("waytail.backend.run_tailscale")
    def test_invalid_counters_fall_back_to_zero(self, run) -> None:
        data = status_data()
        data["Peer"]["device"].update(RxBytes="invalid", TxBytes={})
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertEqual((status.devices[0].rx, status.devices[0].tx), (0, 0))

    @patch("waytail.backend.run_tailscale")
    def test_infinite_numbers_fall_back_to_the_default(self, run) -> None:
        data = status_data()
        data["Peer"]["device"].update(RxBytes=float("inf"), TxBytes=float("-inf"))
        data["Peer"]["london-b"]["Location"]["Priority"] = float("inf")
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertEqual((status.devices[0].rx, status.devices[0].tx), (0, 0))
        london = next(node for node in status.exit_nodes if node.city == "London")
        self.assertEqual((london.priority, london.ip), (0, "100.64.0.4"))

    @patch("waytail.backend.run_tailscale")
    def test_status_groups_provider_exits_and_keeps_tailnet_exits_as_devices(self, run) -> None:
        run.return_value = json.dumps(status_data())

        status = backend.load_status()

        self.assertEqual(
            [device.hostname for device in status.devices],
            ["laptop", "server", "located"],
        )
        self.assertEqual(status.devices[0].cur_addr, "192.0.2.2:41641")
        self.assertEqual(status.devices[2].ips, ())
        self.assertEqual(len(status.exit_nodes), 3)
        london = next(node for node in status.exit_nodes if node.city == "London")
        edinburgh = next(node for node in status.exit_nodes if node.city == "Edinburgh")
        tailnet = next(node for node in status.exit_nodes if node.country == "Tailnet")
        self.assertEqual((london.count, london.priority, london.ip), (2, 1, "100.64.0.5"))
        self.assertEqual(edinburgh.priority, 0)
        self.assertEqual(tailnet.label, "server")
        self.assertEqual(status.active_exit_node.ip, "100.64.0.4")
        self.assertEqual(status.active_exit_node.hostname, "london-a")
        self.assertEqual(status.active_exit_node.priority, 0)

    @patch("waytail.backend.run_tailscale")
    def test_devices_of_people_shared_with_are_left_out(self, run) -> None:
        data = status_data()
        data["Peer"]["sharee"] = {"ID": "sharee", "Online": True, "ShareeNode": True}
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertNotIn("sharee", {device.id for device in status.devices})
        self.assertIn("2/3 devices online", backend.waybar_payload()["tooltip"])

    @patch("waytail.backend.run_tailscale")
    def test_devices_and_exit_nodes_are_sorted_for_display(self, run) -> None:
        data = status_data()
        data["Peer"]["device"]["HostName"] = "Zeta"
        data["Peer"]["edinburgh"]["Location"]["City"] = "York, GB"
        data["Peer"]["sydney"] = {
            "ID": "sydney",
            "HostName": "sydney",
            "TailscaleIPs": ["100.64.0.7"],
            "Online": True,
            "ExitNodeOption": True,
            "Location": {"Country": "Australia", "CountryCode": "AU", "City": "Sydney"},
        }
        data["Peer"] = dict(reversed(data["Peer"].items()))
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertEqual(
            [device.hostname for device in status.devices],
            ["server", "Zeta", "located"],
        )
        self.assertEqual(
            [(node.country, node.city) for node in status.exit_nodes],
            [
                ("Australia", "Sydney"),
                ("Tailnet", ""),
                ("United Kingdom", "London"),
                ("United Kingdom", "York"),
            ],
        )

    @patch("waytail.backend.run_tailscale")
    def test_group_availability_does_not_replace_active_server_status(self, run) -> None:
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                data = status_data()
                data["Peer"]["london-a"]["Online"] = False
                if reverse:
                    data["Peer"] = dict(reversed(data["Peer"].items()))
                run.return_value = json.dumps(data)

                status = backend.load_status()

                self.assertEqual(status.active_exit_node.ip, "100.64.0.4")
                self.assertFalse(status.active_exit_node.online)
                group = next(node for node in status.exit_nodes if node.city == "London")
                self.assertTrue(group.active)
                self.assertTrue(group.online)
                self.assertEqual(group.ip, "100.64.0.5")

    @patch("waytail.backend.run_tailscale")
    def test_group_connects_through_its_best_server(self, run) -> None:
        for name, london_a, london_b, reverse, expected in (
            ("online beats priority", (True, 0), (False, 9), False, "100.64.0.4"),
            ("then the higher priority", (True, 1), (True, 5), False, "100.64.0.5"),
            ("the first listed wins a tie", (True, 5), (True, 5), False, "100.64.0.4"),
            ("whichever that is", (True, 5), (True, 5), True, "100.64.0.5"),
            ("offline servers still rank", (False, 2), (False, 1), False, "100.64.0.4"),
        ):
            with self.subTest(name):
                data = status_data()
                for peer, (online, priority) in (("london-a", london_a), ("london-b", london_b)):
                    data["Peer"][peer]["Online"] = online
                    data["Peer"][peer]["Location"]["Priority"] = priority
                if reverse:
                    data["Peer"] = dict(reversed(data["Peer"].items()))
                run.return_value = json.dumps(data)

                group = next(
                    node for node in backend.load_status().exit_nodes if node.city == "London"
                )

                self.assertEqual(group.ip, expected)
                self.assertEqual(group.count, 2)
                self.assertEqual(group.online, london_a[0] or london_b[0])

    @patch("waytail.backend.run_tailscale", return_value="[]")
    def test_status_rejects_non_object_json(self, _run) -> None:
        with self.assertRaisesRegex(backend.WaytailError, "expected a JSON object"):
            backend.load_status()

    @patch("waytail.backend.run_tailscale")
    def test_selected_exit_survives_withdrawn_capability(self, run) -> None:
        data = status_data()
        data["Peer"]["london-a"]["ExitNode"] = False
        selected = data["Peer"]["tailnet-exit"]
        selected["ExitNodeOption"] = False
        selected["ExitNode"] = True
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertEqual(status.active_exit_node.hostname, "server")
        self.assertIn(status.active_exit_node, status.exit_nodes)
        self.assertIn("exit-node", backend.waybar_payload()["class"])

    @patch("waytail.backend.run_tailscale")
    def test_exit_status_identifies_selected_peer(self, run) -> None:
        data = status_data()
        data["ExitNodeStatus"] = {"ID": "tailnet-exit", "Online": True}
        data["Peer"]["tailnet-exit"]["ExitNodeOption"] = False
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertEqual(status.active_exit_node.ip, "100.64.0.3")
        self.assertEqual(sum(node.active for node in status.exit_nodes), 1)

    @patch("waytail.backend.run_tailscale")
    def test_exit_status_preserves_selection_when_peer_is_missing(self, run) -> None:
        data = status_data()
        data["Peer"] = {}
        data["ExitNodeStatus"] = {
            "ID": "missing-exit",
            "Online": True,
            "TailscaleIPs": ["100.64.0.9/32", "fd7a:115c:a1e0::9/128"],
        }
        run.return_value = json.dumps(data)

        status = backend.load_status()

        self.assertEqual(status.active_exit_node.ip, "100.64.0.9")
        self.assertFalse(status.active_exit_node.online)
        self.assertIn(status.active_exit_node, status.exit_nodes)
        self.assertIn("exit-node", backend.waybar_payload()["class"])

    @patch("waytail.backend.run_tailscale")
    def test_exit_node_removed_from_the_tailnet_is_offline(self, run) -> None:
        data = status_data()
        del data["Peer"]["london-a"]
        for prefs, label in (
            ({"ExitNodeID": "nGone1CNTRL", "ExitNodeIP": ""}, "nGone1CNTRL"),
            ({"ExitNodeID": "", "ExitNodeIP": "100.64.0.9"}, "100.64.0.9"),
        ):
            with self.subTest(prefs=prefs):
                run.side_effect = [json.dumps(data), json.dumps(prefs)] * 2

                status = backend.load_status()

                self.assertEqual(status.active_exit_node.label, label)
                self.assertFalse(status.active_exit_node.online)
                self.assertIn(status.active_exit_node, status.exit_nodes)
                payload = backend.waybar_payload()
                self.assertEqual(payload["alt"], "exit-node-offline")
                self.assertIn(f"Exit node · {label} (offline)", payload["tooltip"])
        run.assert_called_with("debug", "prefs")

    @patch("waytail.backend.run_tailscale")
    def test_no_exit_node_is_reported_without_a_preference_for_one(self, run) -> None:
        data = status_data()
        del data["Peer"]["london-a"]
        for prefs in (
            '{"ExitNodeID": "", "ExitNodeIP": ""}',
            "[]",
            "not JSON",
            backend.WaytailError("unknown subcommand"),
        ):
            with self.subTest(prefs=prefs):
                run.side_effect = [json.dumps(data), prefs]

                self.assertIsNone(backend.load_status().active_exit_node)

    @patch("waytail.backend.run_tailscale")
    def test_preferences_are_read_only_when_status_names_no_exit(self, run) -> None:
        stopped = status_data()
        del stopped["Peer"]["london-a"]
        stopped["BackendState"] = "Stopped"
        for data in (status_data(), stopped):
            with self.subTest(state=data["BackendState"]):
                run.reset_mock()
                run.return_value = json.dumps(data)

                backend.load_status()

                run.assert_called_once_with("status", "--json")

    @patch("waytail.backend.load_status")
    def test_waybar_payload_escapes_errors(self, load) -> None:
        load.side_effect = backend.WaytailError("failed <now>")

        payload = backend.waybar_payload()

        self.assertEqual(payload["text"], "\u200b")
        self.assertIn("failed &lt;now&gt;", payload["tooltip"])
        self.assertEqual(payload["class"], ["error", "disconnected"])

    @patch("waytail.backend.run_tailscale")
    def test_waybar_reports_connection_and_escapes_exit_labels(self, run) -> None:
        data = status_data()
        data["Peer"]["london-a"]["Location"]["City"] = "<London & City>"
        run.return_value = json.dumps(data)

        payload = backend.waybar_payload()

        self.assertEqual(payload["class"], ["connected", "exit-node"])
        self.assertIn("2/3 devices online", payload["tooltip"])
        self.assertIn("&lt;London &amp; City&gt;", payload["tooltip"])

    @patch("waytail.backend.run_tailscale")
    def test_waybar_flags_an_exit_node_that_is_offline(self, run) -> None:
        data = status_data()
        data["ExitNodeStatus"] = {"ID": "london-a", "Online": False}
        data["Peer"]["london-a"]["Online"] = False
        run.return_value = json.dumps(data)

        payload = backend.waybar_payload()

        self.assertEqual(payload["class"], ["connected", "exit-node", "exit-node-offline"])
        self.assertEqual(payload["alt"], "exit-node-offline")
        self.assertIn("Exit node · London, United Kingdom (offline)", payload["tooltip"])

    @patch("waytail.backend.run_tailscale")
    def test_waybar_lists_health_warnings_only_while_connected(self, run) -> None:
        for state, message, shown in (
            ("Running", "Some peers <advertise> routes", "⚠ Some peers &lt;advertise&gt; routes"),
            ("Stopped", "Tailscale is stopped.", None),
        ):
            with self.subTest(state=state):
                data = status_data()
                data.update(BackendState=state, Health=[message])
                run.return_value = json.dumps(data)

                tooltip = backend.waybar_payload()["tooltip"]

                if shown:
                    self.assertEqual(tooltip.splitlines()[-1], shown)
                else:
                    self.assertNotIn(message, tooltip)

    @patch("waytail.backend.run_tailscale")
    def test_waybar_does_not_show_exit_routing_while_stopped(self, run) -> None:
        data = status_data()
        data["BackendState"] = "Stopped"
        run.return_value = json.dumps(data)

        payload = backend.waybar_payload()

        self.assertEqual(payload["class"], ["disconnected"])
        self.assertIn("Stopped", payload["tooltip"])

    @patch("waytail.backend.run_tailscale")
    def test_waybar_payload_keeps_its_keys_and_alt_states(self, run) -> None:
        direct = status_data()
        direct["Peer"]["london-a"]["ExitNode"] = False
        stopped = status_data()
        stopped["BackendState"] = "Stopped"
        for data, alt in (
            (status_data(), "exit-node"),
            (direct, "connected"),
            (stopped, "disconnected"),
            (None, "error"),
        ):
            with self.subTest(alt=alt):
                run.side_effect = None if data else backend.WaytailError("failed")
                run.return_value = json.dumps(data)

                payload = backend.waybar_payload()

                self.assertEqual(set(payload), {"text", "tooltip", "class", "alt"})
                self.assertEqual(payload["alt"], alt)

    def test_format_bytes_uses_binary_units(self) -> None:
        for value, expected in (
            (0, "0 B"),
            (1023, "1023 B"),
            (1024, "1.0 KiB"),
            (1024**2, "1.0 MiB"),
            (1024**3, "1.0 GiB"),
            (1024**4, "1.0 TiB"),
        ):
            with self.subTest(value=value):
                self.assertEqual(backend.format_bytes(value), expected)

    def test_names_fall_back_to_dns(self) -> None:
        self.assertEqual(backend.clean_name("localhost", "laptop.tailnet.test."), "laptop")
        self.assertEqual(backend.clean_name(None, None), "(unknown)")

    @patch("waytail.backend.run_tailscale")
    def test_exit_selection_does_not_enable_lan_access(self, run) -> None:
        backend.set_exit_node("100.64.0.3")

        run.assert_called_once_with("set", "--exit-node=100.64.0.3", timeout=60)

    @patch("waytail.backend.run_tailscale")
    def test_suggested_exit_node_is_selected(self, run) -> None:
        # Both replies are what Tailscale 1.106.6 prints.
        run.return_value = (
            "Suggested exit node: exita.lab.internal.\n"
            "To accept this suggestion, use `tailscale set --exit-node=exita.lab.internal.`.\n"
        )

        backend.set_suggested_exit_node()

        self.assertEqual(
            run.call_args_list,
            [
                call("exit-node", "suggest"),
                call("set", "--exit-node=exita.lab.internal.", timeout=60),
            ],
        )

    @patch("waytail.backend.run_tailscale")
    def test_missing_suggestion_changes_nothing(self, run) -> None:
        for reply, message in (
            ("No exit node suggestion is available.\n", "No exit node suggestion is available."),
            ("", "Tailscale has no exit node to suggest."),
        ):
            with self.subTest(reply=reply):
                run.reset_mock()
                run.return_value = reply

                with self.assertRaisesRegex(backend.WaytailError, message):
                    backend.set_suggested_exit_node()

                run.assert_called_once_with("exit-node", "suggest")

    @patch("waytail.backend.run_tailscale")
    def test_full_status_reads_the_lan_access_setting(self, run) -> None:
        for reply, expected in (
            ('{"exit-node-allow-lan-access": true}', True),
            ('{"exit-node-allow-lan-access": false}', False),
            ('{"exit-node-allow-lan-access": "yes"}', None),
            ("[]", None),
            ("not JSON", None),
            (backend.WaytailError("unknown subcommand: get"), None),
        ):
            with self.subTest(reply=reply):
                run.side_effect = [json.dumps(status_data()), reply]

                self.assertIs(backend.load_full_status().lan_access, expected)

        run.assert_called_with("get", "--json", "exit-node-allow-lan-access")

    @patch("waytail.backend.run_tailscale")
    def test_lan_access_is_set_explicitly_either_way(self, run) -> None:
        backend.set_lan_access(True)
        backend.set_lan_access(False)

        self.assertEqual(
            run.call_args_list,
            [
                call("set", "--exit-node-allow-lan-access=true", timeout=60),
                call("set", "--exit-node-allow-lan-access=false", timeout=60),
            ],
        )

    @patch("waytail.backend.run_tailscale")
    def test_disconnect_and_clear_exit_run_the_expected_commands(self, run) -> None:
        backend.disconnect()
        backend.clear_exit_node()

        self.assertEqual(
            run.call_args_list,
            [call("down", timeout=60), call("set", "--exit-node=", timeout=60)],
        )

    def test_relative_time_reports_the_largest_whole_unit(self) -> None:
        with patch("waytail.backend.datetime", Clock):
            for stamp, expected in (
                ("2026-08-02T17:59:30Z", "30s ago"),
                ("2026-08-02T17:59:00Z", "1m ago"),
                ("2026-08-02T17:55:00Z", "5m ago"),
                ("2026-08-02T17:00:00Z", "1h ago"),
                ("2026-08-02T15:00:00Z", "3h ago"),
                ("2026-08-01T18:00:00Z", "1d ago"),
                ("2026-07-31T18:00:00Z", "2d ago"),
                ("2026-08-02T18:00:05Z", "0s ago"),
                ("not a timestamp", "—"),
                ("", "—"),
            ):
                with self.subTest(stamp=stamp):
                    self.assertEqual(backend.relative_time(stamp), expected)

    @patch("waytail.backend.run_tailscale")
    def test_connection_summary_names_the_path_to_a_device(self, run) -> None:
        run.return_value = json.dumps(status_data())
        device = backend.load_status().devices[0]
        relayed = replace(device, cur_addr="")
        idle = replace(relayed, active=False)
        for changed, expected in (
            (device, "Direct · 192.0.2.2:41641"),
            (replace(relayed, peer_relay="198.51.100.7:443"), "Peer relay · 198.51.100.7:443"),
            (relayed, "DERP relay · lhr"),
            (replace(idle, last_handshake="2026-08-02T17:55:00Z"), "Idle · 5m ago"),
            (replace(idle, last_handshake="0001-01-01T00:00:00Z"), "Idle"),
            (replace(idle, last_handshake=""), "Idle"),
            (replace(device, active=False, last_handshake=""), "Idle"),
            (replace(idle, peer_relay="198.51.100.7:443", last_handshake=""), "Idle"),
            (replace(device, online=False, last_seen="2026-07-31T18:00:00Z"), "2d ago"),
        ):
            with self.subTest(expected=expected), patch("waytail.backend.datetime", Clock):
                self.assertEqual(backend.connection_summary(changed), expected)

    @patch("waytail.backend.run_tailscale")
    def test_exit_selection_needs_an_address(self, run) -> None:
        for address in ("", "  "):
            with (
                self.subTest(address=address),
                self.assertRaisesRegex(backend.WaytailError, "address is required"),
            ):
                backend.set_exit_node(address)

        run.assert_not_called()

    def test_relative_time_accepts_naive_timestamps(self) -> None:
        self.assertNotEqual(backend.relative_time("2026-08-02T18:00:00"), "—")

    def test_relative_time_accepts_tailscale_timestamps(self) -> None:
        for value in ("2026-08-02T18:00:00.1Z", "2026-08-02T18:00:00.243863788Z"):
            self.assertRegex(backend.relative_time(value), r"^\d+[smhd] ago$")
        self.assertEqual(backend.relative_time("0001-01-01T00:00:00Z"), "never")

    def test_flag_rejects_non_ascii_country_codes(self) -> None:
        self.assertEqual(backend.flag("éé"), "")


class CommandTests(unittest.TestCase):
    @patch("waytail.backend.subprocess.run", side_effect=FileNotFoundError("tailscale missing"))
    def test_missing_executable_reports_a_command_error(self, _run) -> None:
        with self.assertRaisesRegex(backend.WaytailError, "tailscale missing"):
            backend.run_tailscale("status")

    @patch("waytail.backend.subprocess.run")
    def test_tailscale_uses_expected_executable(self, run) -> None:
        run.return_value = SimpleNamespace(returncode=0, stdout="ok", stderr="")

        self.assertEqual(backend.run_tailscale("status"), "ok")

        self.assertEqual(run.call_args.args[0], ["/usr/bin/tailscale", "status"])

    @patch("waytail.backend.subprocess.run")
    def test_tailscale_surfaces_command_errors(self, run) -> None:
        run.return_value = SimpleNamespace(returncode=1, stdout="", stderr="not logged in\n")

        with self.assertRaisesRegex(backend.WaytailError, "not logged in"):
            backend.run_tailscale("status")

    @patch("waytail.backend.subprocess.run", side_effect=subprocess.TimeoutExpired("tailscale", 1))
    def test_tailscale_surfaces_timeouts(self, _run) -> None:
        with self.assertRaises(backend.WaytailError):
            backend.run_tailscale("status")

    @patch("waytail.backend.subprocess.run")
    def test_timeout_preserves_authentication_output(self, run) -> None:
        url = "https://login.tailscale.com/a/test-only"
        for output in (f"To authenticate, visit {url}", url.encode()):
            with self.subTest(output=output):
                run.side_effect = subprocess.TimeoutExpired("tailscale", 1, stderr=output)

                with self.assertRaisesRegex(backend.WaytailError, url):
                    backend.run_tailscale("up", timeout=1)

    @patch("waytail.backend.run_tailscale")
    def test_connect_reports_authentication_requirements_without_starting_up(self, run) -> None:
        for state, message in (
            ("NeedsLogin", 'run "tailscale up" in a terminal'),
            ("NeedsMachineAuth", "contact your tailnet administrator"),
        ):
            with self.subTest(state=state):
                data = status_data()
                data["BackendState"] = state
                run.reset_mock()
                run.return_value = json.dumps(data)

                with self.assertRaisesRegex(backend.WaytailError, message):
                    backend.connect()

                run.assert_called_once_with("status", "--json")

    @patch("waytail.backend.run_tailscale")
    def test_connect_resumes_an_authenticated_connection(self, run) -> None:
        data = status_data()
        data["BackendState"] = "Stopped"
        run.side_effect = [json.dumps(data), ""]

        backend.connect()

        self.assertEqual(run.call_args_list, [call("status", "--json"), call("up", timeout=120)])


class WaybarSignalTests(unittest.TestCase):
    def test_signal_rejects_offsets_outside_the_realtime_range(self) -> None:
        maximum = int(signal.SIGRTMAX) - int(signal.SIGRTMIN)
        for value in (-1, 0, maximum + 1):
            with (
                self.subTest(offset=value),
                patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": str(value)}),
                self.assertRaisesRegex(backend.WaytailError, "must be between"),
            ):
                backend.waybar_signal()

    @patch("waytail.backend.os.kill", side_effect=[ProcessLookupError(), None])
    @patch("waytail.backend._waybar_pids", return_value=(101, 102))
    def test_refresh_continues_when_a_process_exits(self, _pids, kill) -> None:
        with patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": "8"}):
            self.assertEqual(backend.refresh_waybar(), 1)
        self.assertEqual(kill.call_count, 2)

    def test_signal_uses_configured_realtime_offset(self) -> None:
        maximum = int(signal.SIGRTMAX) - int(signal.SIGRTMIN)
        for offset in (1, 5, maximum):
            with (
                self.subTest(offset=offset),
                patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": str(offset)}),
            ):
                self.assertEqual(backend.waybar_signal(), int(signal.SIGRTMIN) + offset)

    def test_signal_rejects_invalid_offset(self) -> None:
        with (
            patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": "invalid"}),
            self.assertRaises(backend.WaytailError),
        ):
            backend.waybar_signal()

    def test_process_discovery_only_returns_current_users_waybar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            (proc / "101").mkdir()
            (proc / "101" / "comm").write_text("waybar\n", encoding="utf-8")
            (proc / "102").mkdir()
            (proc / "102" / "comm").write_text("python\n", encoding="utf-8")
            (proc / "103").mkdir()
            (proc / "103" / "comm").write_bytes(b"\xff\xfe\n")
            (proc / "self").mkdir()

            self.assertEqual(backend._waybar_pids(proc), (101,))
            with patch("waytail.backend.os.getuid", return_value=os.getuid() + 1):
                self.assertEqual(backend._waybar_pids(proc), ())

    @patch("waytail.backend.os.kill")
    @patch("waytail.backend._waybar_pids", return_value=(101, 102))
    def test_refresh_signals_every_waybar_process(self, _pids, kill) -> None:
        with patch.dict(os.environ, {"WAYTAIL_WAYBAR_SIGNAL": "8"}):
            count = backend.refresh_waybar()

        expected_signal = int(signal.SIGRTMIN) + 8
        self.assertEqual(
            kill.call_args_list,
            [call(101, expected_signal), call(102, expected_signal)],
        )
        self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
