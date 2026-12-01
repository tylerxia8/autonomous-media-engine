"""Synthetic local checkout dispatch tests; no provider calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from aame.finance import FinanceLedger, FinanceError
from aame.pilot_preflight import _open, _canonical, _digest
from aame.pilot_checkout_binding import reserve_binding
from aame.pilot_approval_evidence import record_approval, hold_order, revoke_approval
from aame.pilot_checkout_dispatch import claim_request, record_origin, require_origin


class CheckoutDispatchTests(unittest.TestCase):
    def setUp(self, approved=True, legacy_expanded=False):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.db = Path(scratch.name) / "private.sqlite"
        self.ledger = FinanceLedger(self.db, launch_at=datetime(2000, 1, 1, tzinfo=timezone.utc))
        if legacy_expanded:
            # Simulate an expanded generic ledger before the pilot journal
            # existed; never bypass containment to seed a new pilot allocation.
            now = datetime.now(timezone.utc)
            self.ledger.record_event("synthetic_receipt", "cash", 10,
                now=now, evidence="synthetic_bank_credit")
            self.ledger.record_earned_allocation("synthetic_receipt",
                order_ref="synthetic_order",
                acceptance_evidence="synthetic_acceptance", now=now)
            self.ledger.authorize_limits(initial_cents=5000, first_week_cents=3000,
                monthly_cents=30000, approval_ref="synthetic_expansion", now=now)
            self.assertTrue(self.ledger.report(now=now)["verified_cash_break_even"])
        plan = {"schema": 1, "order_ref": "order", "currency": "usd",
                "amount_cents": 7500, "count": 3,
                "windows": [[0, 20000], [20000, 40000], [40000, 60000]]}
        payload = _canonical(plan)
        with closing(_open(self.db)) as con, con:
            con.execute("INSERT INTO pilot_preflight VALUES (?,?,?)",
                        ("order", payload, _digest(payload)))
        self.binding = reserve_binding(self.db, "order", account_ref="fixture", live=False)
        if approved:
            self.approval = self.approve()
        self.fields = {
            "mode": "payment",
            "adaptive_pricing[enabled]": "false",
            "payment_method_types[0]": "card",
            "client_reference_id": "order",
            "metadata[aame_plan_sha256]": self.binding["descriptor"]["plan_sha256"],
            "metadata[aame_attempt_ref]": self.binding["attempt_ref"],
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": "7500",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][product_data][name]": "Synthetic pilot",
            "success_url": "https://example.invalid/success",
            "cancel_url": "https://example.invalid/cancel",
        }

    def approve(self):
        now = int(time.time())
        return record_approval(self.db, "order",
            plan_sha256=self.binding["descriptor"]["plan_sha256"],
            evidence_ref="synthetic_proof", approver_ref="synthetic_customer",
            approved_at=now, expires_at=now + 600)

    def assert_no_claim(self):
        with closing(_open(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM pilot_checkout_dispatch").fetchone()[0], 0)

    def test_missing_approval_cannot_claim(self):
        self.setUp(approved=False)
        with self.assertRaisesRegex(ValueError, "no customer approval"):
            self.claim()
        self.assert_no_claim()
        self.approve()
        self.assertTrue(self.claim()["claimed"])

    def test_cancelled_before_first_claim(self):
        hold_order(self.db, "order", cancellation_ref="synthetic_cancel")
        with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
            self.claim()
        self.assert_no_claim()

    def test_revoked_before_first_claim(self):
        revoke_approval(self.db, "order", evidence_sha256=self.approval["evidence_sha256"])
        with self.assertRaisesRegex(ValueError, "approval revoked"):
            self.claim()
        self.assert_no_claim()

    def test_expired_first_claim_holds_even_after_clock_rollback(self):
        with patch("aame.pilot_checkout_dispatch.time.time", return_value=self.approval["record"]["expires_at"]):
            with self.assertRaisesRegex(ValueError, "approval expired"):
                self.claim()
        self.assert_no_claim()
        with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
            self.claim()
        self.assert_no_claim()

    def claim(self, **overrides):
        args = dict(account_ref="fixture", live=False,
                    api_version="2025-02-24.acacia", body=urlencode(self.fields),
                    ledger=self.ledger, worst_case_cents=0)
        args.update(overrides)
        return claim_request(self.db, "order", **args)

    def origin(self, digest, session_id="cs_fixture"):
        return record_origin(self.db, "order", account_ref="fixture",
                             live=False, request_sha256=digest, session_id=session_id)

    def require(self, session_id):
        return require_origin(self.db, "order", account_ref="fixture",
                              live=False, session_id=session_id)

    def test_concurrent_and_restart_only_one_claim(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.claim(), range(8)))
        self.assertEqual(sum(row["claimed"] for row in rows), 1)
        self.assertEqual(len({row["request_sha256"] for row in rows}), 1)
        self.assertEqual(rows[0]["request"]["approval_sha256"], self.approval["evidence_sha256"])
        self.assertEqual(len({row["request"]["first_claim_unix"] for row in rows}), 1)
        self.assertFalse(self.claim()["claimed"])
        for flag in ("live_enabled", "checkout_authorized",
                     "fulfillment_authorized", "cash_verified"):
            self.assertIs(rows[0][flag], False)

    def test_cost_hold_and_claim_commit_together(self):
        now = datetime.now(timezone.utc)
        self.ledger.authorize_limits(initial_cents=5, first_week_cents=5,
            monthly_cents=5, approval_ref="synthetic_owner", now=now)
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.claim(worst_case_cents=5), range(8)))
        self.assertEqual(sum(row["claimed"] for row in rows), 1)
        self.assertEqual(self.ledger.report(now=now)["reserved_cents"], 5)
        self.assertEqual(rows[0]["request"]["worst_case_cents"], 5)
        self.assertFalse(self.claim(worst_case_cents=5)["claimed"])
        with self.assertRaisesRegex(ValueError, "cost binding changed"):
            self.claim(worst_case_cents=4)

    def test_paid_denial_and_reused_hold_do_not_claim(self):
        with self.assertRaises(FinanceError):
            self.claim(worst_case_cents=1)
        self.assert_no_claim()
        key = "pilot-checkout:" + self.binding["attempt_ref"]
        now = datetime.now(timezone.utc)
        self.ledger.reserve(key, 0, now=now)
        self.ledger.resolve(key, expense_cents=0, now=now, evidence="synthetic")
        with self.assertRaisesRegex(FinanceError, "already exists"):
            self.claim()
        self.assert_no_claim()

    def test_failed_insert_rolls_back_budget(self):
        now = datetime.now(timezone.utc)
        self.ledger.authorize_limits(initial_cents=5, first_week_cents=5,
            monthly_cents=5, approval_ref="synthetic_owner", now=now)
        with closing(_open(self.db)) as con, con:
            con.execute("""CREATE TRIGGER reject_claim BEFORE INSERT ON pilot_checkout_dispatch
                BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END""")
        import sqlite3
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic insert failure"):
            self.claim(worst_case_cents=5)
        self.assert_no_claim()
        self.assertEqual(self.ledger.report(now=now)["reserved_cents"], 0)
        with closing(_open(self.db)) as con, con:
            con.execute("DROP TRIGGER reject_claim")
        self.assertTrue(self.claim(worst_case_cents=5)["claimed"])

    def test_distinct_orders_compete_for_one_budget(self):
        now = datetime.now(timezone.utc)
        self.ledger.authorize_limits(initial_cents=5, first_week_cents=5,
            monthly_cents=5, approval_ref="synthetic_owner", now=now)
        other = "other_order"
        plan = {"schema": 1, "order_ref": other, "currency": "usd",
                "amount_cents": 7500, "count": 3,
                "windows": [[0, 20000], [20000, 40000], [40000, 60000]]}
        payload = _canonical(plan)
        with closing(_open(self.db)) as con, con:
            con.execute("INSERT INTO pilot_preflight VALUES (?,?,?)",
                        (other, payload, _digest(payload)))
        binding = reserve_binding(self.db, other, account_ref="fixture", live=False)
        approved_at = int(time.time())
        record_approval(self.db, other,
            plan_sha256=binding["descriptor"]["plan_sha256"],
            evidence_ref="synthetic_other_proof", approver_ref="synthetic_customer",
            approved_at=approved_at, expires_at=approved_at + 600)
        fields = dict(self.fields, **{
            "client_reference_id": other,
            "metadata[aame_plan_sha256]": binding["descriptor"]["plan_sha256"],
            "metadata[aame_attempt_ref]": binding["attempt_ref"],
        })

        def attempt(order):
            try:
                result = (self.claim(worst_case_cents=5) if order == "order" else
                    claim_request(self.db, other, account_ref="fixture", live=False,
                        api_version="2025-02-24.acacia", body=urlencode(fields),
                        ledger=self.ledger, worst_case_cents=5))
                return order, result["claimed"]
            except FinanceError as error:
                self.assertIn("cumulative spending cap", str(error))
                return order, False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(attempt, ("order", other)))
        self.assertEqual(sum(results.values()), 1)
        winner = next(order for order, claimed in results.items() if claimed)
        expected_key = "pilot-checkout:" + (
            self.binding if winner == "order" else binding)["attempt_ref"]
        with closing(_open(self.db)) as con:
            self.assertEqual([row[0] for row in con.execute(
                "SELECT order_ref FROM pilot_checkout_dispatch")], [winner])
            self.assertEqual([tuple(row) for row in con.execute(
                "SELECT key, reserved_cents FROM reservations")], [(expected_key, 5)])
        self.assertEqual(self.ledger.report(now=now)["reserved_cents"], 5)
        # Cancellation after a claim is not proof that no external cost occurred.
        hold_order(self.db, winner, cancellation_ref="synthetic_late_cancel")
        self.assertEqual(self.ledger.report(now=now)["reserved_cents"], 5)
        self.assertFalse(attempt(winner)[1])

    def test_cancelled_or_expired_paid_claim_leaves_no_reservation(self):
        for mode in ("cancelled", "expired"):
            with self.subTest(mode=mode):
                self.setUp()
                now = datetime.now(timezone.utc)
                self.ledger.authorize_limits(initial_cents=5, first_week_cents=5,
                    monthly_cents=5, approval_ref="synthetic_owner", now=now)
                if mode == "cancelled":
                    hold_order(self.db, "order", cancellation_ref="synthetic_cancel")
                    with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
                        self.claim(worst_case_cents=5)
                else:
                    with patch("aame.pilot_checkout_dispatch.time.time",
                               return_value=self.approval["record"]["expires_at"]):
                        with self.assertRaisesRegex(ValueError, "approval expired"):
                            self.claim(worst_case_cents=5)
                with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
                    self.claim(worst_case_cents=5)
                self.assert_no_claim()
                with closing(_open(self.db)) as con:
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)
                self.assertEqual(self.ledger.report(now=now)["reserved_cents"], 0)

    def test_legacy_expansion_held_before_and_after_reversal_and_restart(self):
        self.setUp(legacy_expanded=True)
        now = datetime.now(timezone.utc)
        held = self.ledger.report(now=now)
        self.assertTrue(held["pilot_earned_allocation_held"])
        self.assertTrue(held["paid_work_frozen"])
        self.assertFalse(held["verified_cash_break_even"])
        self.assertEqual(held["received_cash_cents"], 10)
        self.assertEqual(held["earned_cleared_cash_cents"], 0)
        with self.assertRaisesRegex(FinanceError, "expanded spending requires earned cash"):
            self.claim(worst_case_cents=1)
        self.assert_no_claim()
        self.ledger.record_event("synthetic_reversal", "reversal", 10,
            now=now, evidence="synthetic_bank_reversal", reverses="synthetic_receipt")
        # Reopen the durable ledger, not just the in-memory test object.
        self.ledger = FinanceLedger(self.db,
            launch_at=datetime(2000, 1, 1, tzinfo=timezone.utc))
        before = self.ledger.report(now=now)
        self.assertTrue(before["paid_work_frozen"])
        self.assertFalse(before["verified_cash_break_even"])
        self.assertEqual(before["received_cash_cents"], 0)
        with self.assertRaisesRegex(FinanceError, "expanded spending requires earned cash"):
            self.claim(worst_case_cents=1)
        self.assert_no_claim()
        with closing(_open(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)
        after = self.ledger.report(now=now)
        self.assertEqual(before, after)

    def test_timeout_no_replay_or_metadata_recovery(self):
        self.claim()
        self.assertFalse(self.claim()["claimed"])
        with self.assertRaises(ValueError):
            self.require("cs_guessed")

    def test_exact_request_cannot_change(self):
        self.claim()
        changed = dict(self.fields, success_url="https://example.invalid/other")
        for args in (dict(body=urlencode(changed)),
                     dict(api_version="2025-03-31.basil"),
                     dict(account_ref="other"), dict(live=True)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.claim(**args)

    def test_wrong_amount_duplicate_and_extra_fields(self):
        for fields in (dict(self.fields, **{"line_items[0][price_data][unit_amount]": "2500"}),
                       dict(self.fields, customer_email="fixture@example.invalid")):
            with self.assertRaises(ValueError):
                self.claim(body=urlencode(fields))
        with self.assertRaises(ValueError):
            self.claim(body=urlencode(self.fields) + "&mode=payment")
        self.assertTrue(self.claim()["claimed"])

    def test_fixed_currency_and_card_only_are_explicit(self):
        for field, bad in (("adaptive_pricing[enabled]", "true"),
                           ("payment_method_types[0]", "us_bank_account")):
            for changed in (dict(self.fields, **{field: bad}),
                            {k: v for k, v in self.fields.items() if k != field}):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self.claim(body=urlencode(changed))
        with self.assertRaises(ValueError):
            self.claim(body=urlencode(dict(self.fields, **{"payment_method_types[1]": "us_bank_account"})))
        self.assertTrue(self.claim()["claimed"])

    def test_origin_requires_exact_claim_and_is_immutable(self):
        with self.assertRaises(ValueError):
            self.origin("missing")
        claimed = self.claim()
        digest = claimed["request_sha256"]
        with self.assertRaises(ValueError):
            self.origin("wrong")
        with self.assertRaises(ValueError):
            self.origin(digest, "pi_not_session")
        self.assertEqual(self.origin(digest), self.origin(digest))
        self.assertEqual(self.require("cs_fixture")["session_origin"], "cs_fixture")
        with self.assertRaises(ValueError):
            self.origin(digest, "cs_second")
        with self.assertRaises(ValueError):
            self.require("cs_second")
        self.assertFalse(self.claim()["claimed"])
