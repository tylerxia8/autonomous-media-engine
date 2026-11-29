import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from aame.pilot_preflight import _open, _canonical, _digest
from aame.pilot_approval_evidence import (
    record_approval, read_current_approval, revoke_approval, hold_order,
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

    def test_conflicting_current_approval_persists_hold_and_first_record(self):
        first = self.record()
        self.now.return_value = 101
        with self.assertRaisesRegex(ValueError, "irreversible local hold"):
            self.record(evidence_ref="proof_conflict")
        self.now.return_value = 100
        with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
            read_current_approval(self.database, "order_1")
        with self.assertRaises(ValueError):
            self.record()
        with closing(_open(self.database)) as con:
            row = con.execute(
                "SELECT evidence_ref,digest FROM pilot_approval_evidence WHERE order_ref=?",
                ("order_1",)).fetchone()
            self.assertEqual(row, ("proof_1", first["evidence_sha256"]))
            hold = con.execute(
                "SELECT reason,evidence_ref,held_at FROM pilot_approval_hold WHERE order_ref=?",
                ("order_1",)).fetchone()
            self.assertEqual(hold, ("conflicting_approval", "proof_conflict", 101))
        self.assertEqual(hold_order(
            self.database, "order_1", cancellation_ref="later_cancel")["reason"],
            "conflicting_approval")

    def test_invalid_conflicts_do_not_replace_or_hold_current_approval(self):
        first = self.record()
        for change in (dict(plan_sha256="f"*64), dict(approved_at=101),
                       dict(approved_at=80, expires_at=99),
                       dict(evidence_ref="invalid ref")):
            with self.assertRaises(ValueError):
                self.record(**change)
            self.assertEqual(first, read_current_approval(self.database, "order_1"))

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

    def test_cancel_before_plan_or_approval_survives_replay(self):
        held = hold_order(self.database, "order_2", cancellation_ref="cancel_1")
        self.assertFalse(held["authentication_verified"])
        self.assertFalse(held["checkout_authorized"])
        second = self.put_plan(dict(self.plan, order_ref="order_2"))
        self.now.return_value = 101
        self.assertEqual(held, hold_order(
            self.database, "order_2", cancellation_ref="cancel_2"))
        with self.assertRaises(ValueError):
            self.record(order_ref="order_2", plan_sha256=second)
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_2")

    def test_observed_expiry_persists_across_clock_rollback(self):
        self.record()
        self.now.return_value = 120
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")
        self.now.return_value = 100
        with self.assertRaises(ValueError):
            self.record()
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")

    def test_time_sampled_after_write_lock(self):
        from aame import pilot_approval_evidence as approval
        original = approval._open
        clock = self.now

        class DelayedLock:
            def __init__(self, con):
                self.con = con

            def __enter__(self):
                self.con.__enter__()
                return self

            def __exit__(self, *args):
                return self.con.__exit__(*args)

            def close(self):
                self.con.close()

            def execute(self, sql, *args):
                result = self.con.execute(sql, *args)
                if sql == "BEGIN IMMEDIATE":
                    clock.return_value = 120
                return result

        with patch.object(approval, "_open",
                          side_effect=lambda db: DelayedLock(original(db))):
            with self.assertRaises(ValueError):
                self.record()
        self.now.return_value = 100
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")

    def test_cancel_after_approval_blocks_current_read(self):
        self.record()
        hold_order(self.database, "order_1", cancellation_ref="cancel_1")
        with self.assertRaises(ValueError):
            self.record()
        with self.assertRaises(ValueError):
            read_current_approval(self.database, "order_1")
