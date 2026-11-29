import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from aame.pilot_preflight import _open, _canonical, _digest
from aame.pilot_approval_evidence import (
    record_approval, read_current_approval, revoke_approval,
)


class ApprovalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = Path(self.tmp.name) / "test.sqlite"
        self.plan = dict(order_ref="order_1", destination_ref="recipient_1",
                         windows=[[0, 20000]], source_sha256="a"*64)
        self.sha = self.put_plan(self.plan)
        self.clock = patch("aame.pilot_approval_evidence.time.time", return_value=100)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def put_plan(self, plan):
        payload = _canonical(plan)
        sha = _digest(payload)
        with closing(_open(self.database)) as con, con:
            con.execute("INSERT OR REPLACE INTO pilot_preflight VALUES (?,?,?)",
                        (plan["order_ref"], payload, sha))
        return sha

    def record(self, **overrides):
        args = dict(order_ref="order_1", plan_sha256=self.sha, evidence_ref="proof_1",
                    approver_ref="customer_1", approved_at=90, expires_at=120)
        args.update(overrides)
        return record_approval(self.database, **args)

    def test_exact_replay_and_restart_never_authorize(self):
        result = self.record()
        self.assertEqual(result, self.record())
        self.assertEqual(result, read_current_approval(self.database, "order_1"))
        for key in ("authentication_verified", "checkout_authorized",
                    "fulfillment_authorized", "cash_verified", "live_enabled"):
            self.assertIs(result[key], False)

    def test_absent_wrong_or_changed_approval(self):
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")
        with self.assertRaises(ValueError):
            self.record(plan_sha256="f"*64)
        self.record()
        for change in (dict(approver_ref="other"), dict(expires_at=121),
                       dict(evidence_ref="proof_2")):
            with self.assertRaises(ValueError):
                self.record(**change)

    def test_timestamp_boundaries(self):
        for change in (dict(approved_at=101), dict(expires_at=100),
                       dict(approved_at=True), dict(expires_at=120.0)):
            with self.assertRaises(ValueError):
                self.record(**change)
        self.record()
        self.now.return_value = 120
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")

    def test_changed_plan_and_cross_order_reuse(self):
        self.record()
        second = self.put_plan(dict(self.plan, order_ref="order_2"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.record(order_ref="order_2", plan_sha256=second)
        self.put_plan(dict(self.plan, destination_ref="other"))
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")

    def test_revocation_irreversible_and_exact(self):
        result = self.record()
        with self.assertRaises(ValueError):
            revoke_approval(self.database, "order_1", evidence_sha256="wrong")
        revoked = revoke_approval(self.database, "order_1",
                                  evidence_sha256=result["evidence_sha256"])
        self.now.return_value = 101
        self.assertEqual(revoked, revoke_approval(
            self.database, "order_1", evidence_sha256=result["evidence_sha256"]))
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")
        with self.assertRaises(ValueError):
            self.record()
