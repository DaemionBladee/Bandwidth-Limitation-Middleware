import json
import unittest
from contextlib import chdir
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from bandwidth import cli, ise_setup
from bandwidth.config import Settings, settings
from bandwidth.ise import ISEConnection, ISEError
from bandwidth.ise_anc import ANCISE, load_anc_contract


def active_list(sessions):
    rows = "".join(
        f"<activeSession><user_name>{user}</user_name><calling_station_id>{mac}</calling_station_id>"
        f"<nas_ip_address>{ipv4}</nas_ip_address><nas_ipv6_address>{ipv6}</nas_ipv6_address></activeSession>"
        for user, mac, ipv4, ipv6 in sessions
    )
    return httpx.Response(200, text=f'<activeList noOfActiveSession="{len(sessions)}">{rows}</activeList>')


class NASDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.sessions = [
            ("pilot", "02-11-22-33-44-55", "192.0.2.13", "::"),
            ("other", "02-11-22-33-44-66", "192.0.2.44", ""),
            ("pilot", "non-device", "192.0.2.55", ""),
        ]
        self.client = httpx.Client(
            base_url="https://ise.example.test", transport=httpx.MockTransport(self.respond)
        )
        self.addCleanup(self.client.close)
        self.enterContext(patch("builtins.print"))

    def respond(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/admin/API/mnt/Session/ActiveList")
        return active_list(self.sessions)

    def discover(self, *answers):
        with patch("bandwidth.ise_setup.prompt", side_effect=answers) as prompt:
            result = ise_setup.discover_nas(self.client)
            self.assertEqual(prompt.call_count, len(answers))
            return result

    def test_single_unique_nas_requires_confirmation(self):
        self.sessions[1] = ("other", "02-11-22-33-44-66", "192.0.2.13", "")
        self.sessions.append(("bad", "02-11-22-33-44-77", "invalid", ""))
        self.assertEqual(self.discover("", "yes"), {ip_address("192.0.2.13")})
        self.assertIsNone(self.discover("later"))

    def test_only_explicitly_selected_networks_are_used(self):
        self.sessions.append(("third", "02-11-22-33-44-77", "0.0.0.0", "2001:db8::1"))
        self.assertEqual(self.discover("0", "2,4", "1, 3"), {ip_address("192.0.2.13"), ip_address("2001:db8::1")})

    def test_pilot_filter_keeps_exact_username_and_selection(self):
        self.assertEqual(self.discover("pilot", "pilot", "y"), {ip_address("192.0.2.13")})
        self.sessions.append(("pilot", "02-11-22-33-44-77", "192.0.2.20", ""))
        self.assertEqual(self.discover("pilot", "pilot", "2"), {ip_address("192.0.2.20")})
        with self.assertRaisesRegex(ISEError, "No active pilot"):
            self.discover("pilot", "Pilot")

    def test_empty_list_allows_manual_scope_or_deferral(self):
        self.sessions.clear()
        self.assertIsNone(self.discover("later"))
        self.assertEqual(
            self.discover("manual", "192.0.2.13, 2001:db8::1"),
            {ip_address("192.0.2.13"), ip_address("2001:db8::1")},
        )

    def test_invalid_manual_input_never_selects_a_default_network(self):
        for value in ("", "192.0.2.13,bad", "::", "0.0.0.0", "224.0.0.1", "127.0.0.1", "192.0.2.0/24"):
            with self.subTest(value=value):
                self.assertIsNone(self.discover("manual", value, "later"))

    def test_failed_mnt_lookup_is_not_an_empty_inventory(self):
        denied = httpx.Response(403, request=httpx.Request("GET", "https://ise.example.test"))
        with patch.object(self.client, "get", return_value=denied), self.assertRaisesRegex(ISEError, "HTTP 403"):
            self.discover()


class ANCSetupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.enterContext(patch("builtins.print"))
        settings.cache_clear()
        self.addCleanup(settings.cache_clear)
        Path(".env").write_text("ACCOUNTING_SOURCE=mock\nISE_MODE=mock\n")
        self.sessions = []
        self.assigned = []
        self.paths = []
        self.fail_at = None
        self.enterContext(patch.object(ISEConnection, "client", side_effect=self.client))
        self.credentials = self.enterContext(
            patch("bandwidth.ise_setup.prompt_ise_credentials", return_value=("api", "test"))
        )
        self.enterContext(patch("bandwidth.ise_setup.route_address", return_value="192.0.2.40"))

    def client(self):
        return httpx.Client(base_url="https://ise.example.test", transport=httpx.MockTransport(self.respond))

    def respond(self, request):
        self.assertEqual(request.method, "GET")
        path = request.url.path
        self.paths.append(path)
        if path == self.fail_at:
            return httpx.Response(403)
        if path == "/ers/config/op/systemconfig/iseversion":
            return httpx.Response(
                200,
                json={
                    "OperationResult": {
                        "resultValue": [
                            {"name": "Version", "value": "3.4.0.608"},
                            {"name": "Patch Information", "value": "7"},
                        ]
                    }
                },
            )
        if path == "/admin/API/mnt/Session/ActiveList":
            return active_list(self.sessions)
        if path == "/ers/config/ancpolicy":
            return httpx.Response(
                200, json={"SearchResult": {"total": 1, "resources": [{"id": "test", "name": "test"}]}}
            )
        if path == "/ers/config/ancpolicy/name/test":
            return httpx.Response(200, json={"ErsAncPolicy": {"name": "test", "actions": ["REAUTHENTICATE"]}})
        if path == "/ers/config/ancendpoint":
            return httpx.Response(
                200, json={"SearchResult": {"total": len(self.assigned), "resources": self.assigned}}
            )
        self.fail(path)

    def configure(self, *answers):
        with patch("builtins.input", side_effect=["ise.example.test", "", "", *answers]):
            ise_setup.configure()
        settings.cache_clear()

    def test_defer_then_resume_with_saved_credentials_and_preserve_contract(self):
        self.configure("later")
        self.assertFalse(ise_setup.CONTRACT_FILE.exists())
        self.assertFalse(ise_setup.CAPTURE_FILE.exists())
        self.assertEqual(settings().accounting_source, "mock")
        self.assertEqual(settings().ise_mode, "mock")
        with self.assertRaisesRegex(ISEError, "select Wi-Fi NAS"):
            ise_setup.enable_live()
        self.sessions = [("pilot", "02-11-22-33-44-55", "192.0.2.13", "")]
        with patch("builtins.input", side_effect=["", "", "", "yes"]):
            ise_setup.configure()
        settings.cache_clear()
        self.credentials.assert_called_once()
        self.assertEqual(load_anc_contract(ise_setup.CONTRACT_FILE).nas_ips, {ip_address("192.0.2.13")})
        self.assertTrue(ise_setup.CAPTURE_FILE.is_file())
        self.assertEqual(settings().accounting_source, "cisco-ise-jsonl")
        self.assertEqual(settings().ise_mode, "mock")
        original = ise_setup.CONTRACT_FILE.read_bytes()
        self.sessions.clear()
        self.paths.clear()
        ise_setup.configure()
        self.assertEqual(self.paths, [])
        self.assertEqual(ise_setup.CONTRACT_FILE.read_bytes(), original)

    def test_existing_contract_is_reused_without_discovery_or_rewriting(self):
        original = json.dumps(
            {
                "version": "3.4.0.608",
                "patch": 7,
                "nas_ips": ["192.0.2.24"],
                "request_format": "ers-anc-endpoint",
                "policy_name": "FUP",
            }
        )
        ise_setup.CONTRACT_FILE.parent.mkdir()
        ise_setup.CONTRACT_FILE.write_text(original)
        self.sessions = [("other", "02-11-22-33-44-55", "192.0.2.44", "")]
        self.configure()
        self.assertEqual(self.paths, ["/ers/config/op/systemconfig/iseversion"])
        self.assertEqual(ise_setup.CONTRACT_FILE.read_text(), original)
        self.assertEqual(settings().accounting_source, "cisco-ise-jsonl")

    def test_manual_scope_and_live_preflight_without_active_devices(self):
        self.configure("manual", "192.0.2.13")
        self.paths.clear()
        with patch("builtins.input", return_value=""):
            ise_setup.enable_live()
        self.assertEqual(Settings().ise_mode, "live")
        self.assertEqual(
            self.paths,
            [
                "/ers/config/op/systemconfig/iseversion",
                "/ers/config/ancpolicy",
                "/ers/config/ancpolicy/name/test",
                "/admin/API/mnt/Session/ActiveList",
                "/ers/config/ancendpoint",
            ],
        )

    def test_no_pilot_does_not_bypass_preflight_failures(self):
        self.configure("manual", "192.0.2.13")
        for path in ("/admin/API/mnt/Session/ActiveList", "/ers/config/ancendpoint", "/ers/config/ancpolicy"):
            self.fail_at = path
            with (
                self.subTest(path=path),
                patch("builtins.input", return_value=""),
                self.assertRaisesRegex(ISEError, "403"),
            ):
                ise_setup.enable_live()
            self.assertEqual(Settings().ise_mode, "mock")

    def test_live_requires_valid_scope(self):
        self.configure("manual", "192.0.2.13")
        contract = json.loads(ise_setup.CONTRACT_FILE.read_text())
        for addresses in ([], ["::"], ["invalid"]):
            ise_setup.CONTRACT_FILE.write_text(json.dumps({**contract, "nas_ips": addresses}))
            with (
                self.subTest(addresses=addresses),
                patch("builtins.input", return_value=""),
                self.assertRaises(ISEError),
            ):
                ise_setup.enable_live()
            self.assertEqual(Settings().ise_mode, "mock")

    def test_optional_pilot_keeps_device_checks(self):
        self.configure("manual", "192.0.2.13")
        adapter = ANCISE()
        mac = "02-11-22-33-44-55"
        self.sessions = [("pilot", mac, "192.0.2.44", "")]
        with self.assertRaisesRegex(ISEError, "active pilot"):
            adapter.preflight("pilot")
        self.sessions = [("pilot", mac, "192.0.2.13", ""), ("other", mac, "192.0.2.44", "")]
        with self.assertRaisesRegex(ISEError, "shared"):
            adapter.preflight("pilot")
        self.sessions.pop()
        self.assigned = [{"id": "1", "macAddress": mac, "policyName": "test"}]
        with self.assertRaisesRegex(ISEError, "Clear existing"):
            adapter.preflight("pilot")
        self.assigned.clear()
        adapter.preflight("pilot")

    def test_cli_only_allows_omitting_username_for_anc(self):
        with patch("sys.argv", ["cli", "ise-preflight"]), patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                cli.main()
            self.configure("manual", "192.0.2.13")
            cli.main()
        self.assertEqual(Settings().ise_mode, "mock")
