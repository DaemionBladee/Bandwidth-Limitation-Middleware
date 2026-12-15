import unittest
from ipaddress import ip_address
from unittest.mock import patch

import httpx

from bandwidth.ise import ISEError
from bandwidth.ise_setup import discover_pilot_nas


class PilotNASDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.sessions = [
            ("pilot", "02-11-22-33-44-55", "192.0.2.13", "::"),
            ("other", "02-11-22-33-44-66", "192.0.2.44", ""),
            ("pilot", "non-device", "192.0.2.55", ""),
        ]
        self.client = httpx.Client(base_url="https://ise.example.test", transport=httpx.MockTransport(self.respond))
        self.addCleanup(self.client.close)

    def respond(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/admin/API/mnt/Session/ActiveList")
        rows = "".join(
            f"<activeSession><user_name>{user}</user_name><calling_station_id>{mac}</calling_station_id>"
            f"<nas_ip_address>{ipv4}</nas_ip_address><nas_ipv6_address>{ipv6}</nas_ipv6_address></activeSession>"
            for user, mac, ipv4, ipv6 in self.sessions
        )
        return httpx.Response(200, text=f'<activeList noOfActiveSession="{len(self.sessions)}">{rows}</activeList>')

    def test_single_pilot_nas_is_selected_automatically(self):
        with patch("bandwidth.ise_setup.prompt", return_value="pilot") as prompt:
            self.assertEqual(discover_pilot_nas(self.client), {ip_address("192.0.2.13")})
            prompt.assert_called_once_with("Active pilot Wi-Fi username")

    def test_only_selected_pilot_nas_is_used_when_multiple_are_present(self):
        self.sessions.append(("pilot", "02-11-22-33-44-77", "192.0.2.20", ""))
        with patch("bandwidth.ise_setup.prompt", side_effect=["pilot", "2"]), patch("builtins.print"):
            self.assertEqual(discover_pilot_nas(self.client), {ip_address("192.0.2.20")})
        with (
            patch("bandwidth.ise_setup.prompt", side_effect=["pilot", "0"]),
            patch("builtins.print"),
            self.assertRaisesRegex(ISEError, "Choose only NAS numbers shown"),
        ):
            discover_pilot_nas(self.client)

    def test_missing_pilot_never_uses_another_accounts_nas(self):
        with (
            patch("bandwidth.ise_setup.prompt", return_value="offline"),
            self.assertRaisesRegex(ISEError, "no active pilot session with a NAS address"),
        ):
            discover_pilot_nas(self.client)
