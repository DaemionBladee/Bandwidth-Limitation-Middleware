import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from pydantic import ValidationError

from bandwidth.accounting import MockAccounting, RsyslogAccounting
from bandwidth.ise import ISEError
from bandwidth.ise_anc import ANCISE
from bandwidth.schemas import Measurement, UserCreate


class AccountingInputTests(unittest.TestCase):
    def setUp(self):
        self.record = {
            "record_id": "observation",
            "username": "pilot@example.com",
            "session_id": "session",
            "observed_at": "2020-01-01T00:00:00Z",
            "upload": 20,
            "download": 0,
        }

    def test_accounting_uses_the_same_username_rules_as_registration(self):
        for username in ("pilot account", "pilot\x00account"):
            with self.subTest(username=username):
                with self.assertRaises(ValidationError):
                    UserCreate(username=username)
                with self.assertRaises(ValidationError):
                    Measurement.model_validate({**self.record, "username": username})

    def test_legacy_rsyslog_skips_an_invalid_subscriber_name(self):
        report = {
            "record_id": "observation",
            "User-Name": "pilot account",
            "Acct-Session-Id": "session",
            "Acct-Status-Type": "Start",
            "Event-Timestamp": 1_577_836_800,
        }
        source = RsyslogAccounting("unused.jsonl")
        self.assertIsNone(source.parse_line(json.dumps({"message": json.dumps(report)})))
        report["User-Name"] = self.record["username"]
        parsed = source.parse_line(json.dumps({"message": json.dumps(report)}))
        self.assertEqual(parsed.username, self.record["username"])

    def test_invalid_rows_already_in_the_mock_inbox_do_not_block_the_reader(self):
        db = Mock()
        db.scalars.return_value.all.return_value = [
            SimpleNamespace(id=5, record={**self.record, "username": "pilot account"}),
            SimpleNamespace(id=6, record=self.record),
        ]
        previous = {"id": 4, "rejected_lines": 1}
        records, cursor, full = MockAccounting().fetch(db, previous, limit=2)
        self.assertEqual([record.record_id for record in records], ["observation"])
        self.assertEqual(cursor, {"id": 6, "rejected_lines": 2})
        self.assertEqual(previous, {"id": 4, "rejected_lines": 1})
        self.assertTrue(full)


class ANCReadbackTests(unittest.TestCase):
    def setUp(self):
        self.adapter = Mock(spec=ANCISE)
        self.db = Mock()
        self.client = Mock()
        self.mac = "02:11:22:33:44:55"
        self.new_mac = "02:11:22:33:44:66"

    def test_new_mac_must_be_visible_on_a_configured_nas(self):
        receipt = SimpleNamespace(policy_name="FUP")
        self.adapter.enrolled_devices.return_value = (
            {self.mac},
            {self.mac: {"pilot"}, self.new_mac: {"pilot"}},
        )
        self.adapter.assignments.return_value = {self.mac: "FUP"}
        with self.assertRaisesRegex(ISEError, "ActiveList on a configured NAS"):
            ANCISE.reconcile_devices(
                self.adapter, self.db, self.client, "pilot", "FUP", {self.mac: receipt}, {self.new_mac}
            )
        self.adapter.change.assert_not_called()

    def test_policy_change_cannot_confirm_an_external_replacement(self):
        old_receipt = SimpleNamespace(policy_name="previous-FUP")
        self.adapter.enrolled_devices.return_value = ({self.mac}, {self.mac: {"pilot"}})
        self.adapter.assignments.return_value = {self.mac: "replacement-FUP"}
        self.assertFalse(
            ANCISE.reconcile_devices(
                self.adapter, self.db, self.client, "pilot", "replacement-FUP", {self.mac: old_receipt}, set()
            )
        )
        self.db.delete.assert_called_once_with(old_receipt)
        self.adapter.change.assert_not_called()
        with self.assertRaisesRegex(ISEError, "managed outside this quota"):
            ANCISE.reconcile_devices(self.adapter, self.db, self.client, "pilot", "replacement-FUP", {}, set())
