"""Synthetic completion and acceptance binding; never live cash."""
from concurrent.futures import ThreadPoolExecutor
import time
import sqlite3
import unittest

import test_pilot_private_delivery as fixture
from aame.pilot_approval_evidence import hold_order, revoke_approval
from aame.pilot_delivery_receipt import record_completion, record_acceptance


class DeliveryReceiptTests(unittest.TestCase):
    def setUp(self):
        self.pilot = fixture.PrivateDeliveryClaimTests()
        self.addCleanup(self.pilot.doCleanups)
        self.pilot.setUp()
        self.claim = self.pilot.claim()
        self.db = self.pilot.db
        self.completion = dict(claim_sha256=self.claim["claim_sha256"],
            operation_ref="synthetic_delivery_operation", evidence_ref="synthetic_completion",
            acl_evidence_ref="synthetic_acl", destination_ref="private_fixture",
            artifacts=self.pilot.args["artifacts"], observed_at=int(time.time()),
            complete=True, recipient_only=True)

    def complete(self, **changes):
        return record_completion(self.db, "order", **dict(self.completion, **changes))

    def accept(self, receipt, **changes):
        args = dict(completion_sha256=receipt["evidence_sha256"],
                    claim_sha256=self.claim["claim_sha256"],
                    evidence_ref="synthetic_customer_acceptance",
                    approver_ref="synthetic_customer",
                    accepted_at=int(time.time()))
        return record_acceptance(self.db, "order", **dict(args, **changes))

    def test_exact_complete_acceptance_replay_never_is_cash(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.complete(), range(8)))
        self.assertEqual(len({row["evidence_sha256"] for row in rows}), 1)
        accepted_at = int(time.time())
        with ThreadPoolExecutor(max_workers=4) as pool:
            accepted = list(pool.map(
                lambda _: self.accept(rows[0], accepted_at=accepted_at), range(8)))
        self.assertEqual(len({row["evidence_sha256"] for row in accepted}), 1)
        for row in (rows[0], accepted[0]):
            for key in ("delivery_verified", "earned_revenue", "cash_verified",
                        "live_enabled", "fulfillment_authorized", "authentication_verified"):
                self.assertIs(row[key], False)
        self.assertFalse(accepted[0]["record"]["live"])
        self.assertFalse(self.pilot.claim()["claimed"])
        from datetime import datetime, timezone
        report = self.pilot.ledger.report(now=datetime.now(timezone.utc))
        self.assertEqual(report["received_cash_cents"], 0)
        self.assertEqual(report["earned_cleared_cash_cents"], 0)
        self.assertFalse(report["verified_cash_break_even"])

    def test_partial_public_changed_or_stale_completion_fails(self):
        for changes in (
            dict(complete=False), dict(complete=1), dict(recipient_only=False),
            dict(destination_ref="wrong_destination"),
            dict(claim_sha256="0"*64),
            dict(artifacts=self.completion["artifacts"][:2]),
            dict(artifacts=[dict(a, sha256=str(i+4)*64)
                for i,a in enumerate(self.completion["artifacts"])]),
            dict(observed_at=self.claim["record"]["first_claim_unix"]-1),
            dict(acl_evidence_ref=self.completion["evidence_ref"]),
        ):
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                self.complete(**changes)
        with self.assertRaisesRegex(ValueError, "complete delivery receipt required"):
            self.accept(dict(evidence_sha256="0"*64))
        self.assertFalse(self.pilot.claim()["claimed"])
        receipt = self.complete()
        self.assertEqual(receipt, self.complete())
        with self.assertRaisesRegex(ValueError, "completion evidence changed"):
            self.complete(operation_ref="other_operation")

    def test_acceptance_exact_bundle_and_independent_evidence(self):
        receipt = self.complete()
        for changes in (
            dict(completion_sha256="0"*64), dict(claim_sha256="0"*64),
            dict(evidence_ref=self.completion["evidence_ref"]),
            dict(accepted_at=self.completion["observed_at"]-1),
        ):
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                self.accept(receipt, **changes)
        accepted = self.accept(receipt)
        with self.assertRaisesRegex(ValueError, "acceptance evidence changed"):
            self.accept(receipt, evidence_ref="other_acceptance")
        self.assertEqual(accepted, self.accept(receipt,
            accepted_at=accepted["record"]["accepted_at"]))

    def test_hold_preserves_historical_completion_but_blocks_new_acceptance(self):
        hold_order(self.db, "order", cancellation_ref="synthetic_cancel")
        receipt = self.complete()
        with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
            self.accept(receipt)
        self.assertEqual(receipt, self.complete())
        self.assertFalse(self.pilot.claim()["claimed"])

    def test_operation_index_corruption_blocks_completion_replay_and_acceptance(self):
        receipt = self.complete()
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE pilot_delivery_receipts SET operation_ref=? WHERE order_ref=?",
                        ("synthetic_other_operation", "order"))
        with self.assertRaisesRegex(ValueError, "corrupt delivery evidence"):
            self.complete()
        with self.assertRaisesRegex(ValueError, "corrupt delivery evidence"):
            self.accept(receipt)
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM pilot_delivery_acceptance").fetchone()[0], 0)
        self.assertFalse(self.pilot.claim()["claimed"])

    def test_claim_index_corruption_blocks_delivery_and_acceptance(self):
        for column in ("capture_ref", "charge_id"):
            with self.subTest(column=column):
                with sqlite3.connect(self.db) as con:
                    con.execute(f"UPDATE pilot_private_delivery SET {column}=? WHERE order_ref=?",
                                ("synthetic_corrupt_index", "order"))
                with self.assertRaisesRegex(ValueError, "corrupt private delivery claim"):
                    self.pilot.claim()
                with self.assertRaisesRegex(ValueError, "corrupt private delivery claim"):
                    self.complete()
                with sqlite3.connect(self.db) as con:
                    self.assertEqual(con.execute("SELECT count(*) FROM pilot_delivery_receipts").fetchone()[0], 0)
                    self.assertEqual(con.execute("SELECT count(*) FROM reservations WHERE key LIKE 'pilot-delivery:%'").fetchone()[0], 1)
                    con.execute(f"UPDATE pilot_private_delivery SET {column}=? WHERE order_ref=?",
                                (self.claim["record"][column], "order"))
        receipt = self.complete()
        for column in ("capture_ref", "charge_id"):
            with self.subTest(column=column):
                with sqlite3.connect(self.db) as con:
                    con.execute(f"UPDATE pilot_private_delivery SET {column}=? WHERE order_ref=?",
                                ("synthetic_corrupt_index", "order"))
                with self.assertRaisesRegex(ValueError, "corrupt private delivery claim"):
                    self.complete()
                with self.assertRaisesRegex(ValueError, "corrupt private delivery claim"):
                    self.accept(receipt)
                with sqlite3.connect(self.db) as con:
                    self.assertEqual(con.execute("SELECT count(*) FROM pilot_delivery_receipts").fetchone()[0], 1)
                    self.assertEqual(con.execute("SELECT count(*) FROM pilot_delivery_acceptance").fetchone()[0], 0)
                    self.assertEqual(con.execute("SELECT count(*) FROM reservations WHERE key LIKE 'pilot-delivery:%'").fetchone()[0], 1)
                    con.execute(f"UPDATE pilot_private_delivery SET {column}=? WHERE order_ref=?",
                                (self.claim["record"][column], "order"))
        self.assertEqual(receipt, self.complete())
        self.assertFalse(self.pilot.claim()["claimed"])

    def test_revoked_approval_blocks_first_acceptance_but_preserves_completion(self):
        receipt = self.complete()
        revoke_approval(self.db, "order",
                        evidence_sha256=self.claim["record"]["approval_sha256"])
        with self.assertRaisesRegex(ValueError, "approval revoked"):
            self.accept(receipt)
        self.assertEqual(receipt, self.complete())
        self.assertFalse(self.pilot.claim()["claimed"])
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute(
                "SELECT count(*) FROM pilot_delivery_acceptance").fetchone()[0], 0)

    def test_existing_acceptance_replay_after_revocation_is_historical_only(self):
        receipt = self.complete()
        accepted = self.accept(receipt)
        revoke_approval(self.db, "order",
                        evidence_sha256=self.claim["record"]["approval_sha256"])
        replay = self.accept(receipt, accepted_at=accepted["record"]["accepted_at"])
        self.assertEqual(accepted, replay)
        self.assertFalse(replay["earned_revenue"])
        self.assertFalse(replay["cash_verified"])
        self.assertFalse(replay["fulfillment_authorized"])
        self.assertFalse(self.pilot.claim()["claimed"])


    def test_pilot_generic_earned_allocation_held_even_for_alias(self):
        from datetime import datetime, timezone
        from aame.finance import FinanceError, FinanceLedger
        accepted = self.accept(self.complete())
        now = datetime.now(timezone.utc)
        ledger = self.pilot.ledger
        ledger.record_event("synthetic-bank", "cash", 7500, now=now,
                            evidence="synthetic_bank_statement")
        for order_ref, evidence in (
            ("order", accepted["evidence_sha256"]),
            ("alias", "arbitrary_acceptance"),
        ):
            with self.subTest(order_ref=order_ref), self.assertRaisesRegex(
                    FinanceError, "authenticated exact-order settlement"):
                ledger.record_earned_allocation("synthetic-bank", order_ref=order_ref,
                    acceptance_evidence=evidence, now=now)
        report = ledger.report(now=now)
        self.assertTrue(report["pilot_earned_allocation_held"])
        self.assertEqual(report["received_cash_cents"], 7500)
        self.assertEqual(report["earned_cleared_cash_cents"], 0)
        self.assertFalse(report["verified_cash_break_even"])
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM earned_allocations").fetchone()[0], 0)
            # Simulate a historical classification from before containment.
            con.execute("INSERT INTO earned_allocations VALUES (?,?,?,?)",
                ("synthetic-bank", "historical-alias", "historical-evidence", now.isoformat()))
        ledger.record_earned_allocation("synthetic-bank", order_ref="historical-alias",
            acceptance_evidence="historical-evidence", now=now)
        report = ledger.report(now=now)
        self.assertEqual(report["received_cash_cents"], 7500)
        self.assertEqual(report["unclassified_cleared_cash_cents"], 7500)
        self.assertEqual(report["earned_cleared_cash_cents"], 0)
        self.assertFalse(report["verified_cash_break_even"])
        with self.assertRaisesRegex(FinanceError, "cash break-even"):
            ledger.authorize_limits(initial_cents=5000, first_week_cents=3000,
                monthly_cents=30000, approval_ref="synthetic-expanded", now=now)
