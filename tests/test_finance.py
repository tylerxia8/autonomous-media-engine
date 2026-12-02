from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aame.finance import FinanceError, FinanceLedger


LAUNCH = datetime(2026, 11, 26, tzinfo=timezone.utc)


class FinanceLedgerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.sqlite"
        self.ledger = FinanceLedger(self.path, launch_at=LAUNCH)

    def authorize(self, *, monthly=5_000, reference="owner-1", now=LAUNCH):
        self.ledger.authorize_limits(
            initial_cents=5_000, first_week_cents=3_000, monthly_cents=monthly,
            approval_ref=reference, now=now,
        )

    def test_rejected_newer_revision_blocks_delayed_intermediate_authority(self):
        first = dict(initial_cents=5000, first_week_cents=3000,
                     monthly_cents=5000, approval_ref="allow",
                     decision_revision=1, now=LAUNCH)
        self.ledger.authorize_limits(**first)
        rejected = dict(first, initial_cents=0, first_week_cents=0,
                        monthly_cents=30000, approval_ref="blocked-expansion",
                        decision_revision=3)
        with self.assertRaisesRegex(FinanceError, "cleared cash break-even"):
            self.ledger.authorize_limits(**rejected)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        reopened.authorize_limits(**first)
        with self.assertRaisesRegex(FinanceError, "stale"):
            reopened.authorize_limits(**dict(first, approval_ref="delayed", decision_revision=2))
        with self.assertRaisesRegex(FinanceError, "conflicting current"):
            reopened.authorize_limits(**rejected)
        with self.assertRaisesRegex(FinanceError, "revision required"):
            reopened.authorize_limits(**dict(first, approval_ref="legacy", decision_revision=None))
        self.assertEqual(reopened.report(now=LAUNCH)["limits"]["monthly_cents"], 5000)
        self.assertTrue(reopened.report(now=LAUNCH)["paid_work_frozen"])
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("blocked", 1, now=LAUNCH)
        reopened.authorize_limits(**dict(first, approval_ref="new", decision_revision=4))
        reopened.reserve("allowed", 1, now=LAUNCH)

    def test_authenticated_over_ceiling_revision_freezes_without_applying_caps(self):
        first = dict(initial_cents=5000, first_week_cents=3000,
                     monthly_cents=5000, approval_ref="allow",
                     decision_revision=1, now=LAUNCH)
        self.ledger.authorize_limits(**first)
        # Malformed payloads are not authority observations.
        for malformed in (True, "30001", -1, 10**13):
            with self.assertRaisesRegex(FinanceError, "invalid USD cent amount"):
                self.ledger.authorize_limits(**dict(
                    first, monthly_cents=malformed, approval_ref="malformed",
                    decision_revision=9))
        self.assertFalse(self.ledger.report(now=LAUNCH)["paid_work_frozen"])
        for revision, field, value in (
            (3, "monthly_cents", 30001),
            (4, "initial_cents", 5001),
            (5, "first_week_cents", 3001),
        ):
            with self.assertRaisesRegex(FinanceError, "exceeds hard ceiling"):
                self.ledger.authorize_limits(**dict(
                    first, **{field: value}, approval_ref=f"invalid-{revision}",
                    decision_revision=revision))
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        reopened.authorize_limits(**first)
        with self.assertRaisesRegex(FinanceError, "stale"):
            reopened.authorize_limits(**dict(first, approval_ref="delayed",
                                             decision_revision=2))
        report = reopened.report(now=LAUNCH)
        self.assertTrue(report["paid_work_frozen"])
        self.assertEqual(report["limits"]["monthly_cents"], 5000)
        self.assertEqual(report["limits"]["initial_cents"], 5000)
        self.assertEqual(report["limits"]["first_week_cents"], 3000)
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("blocked", 1, now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "reference already used"):
            reopened.authorize_limits(**dict(first, approval_ref="invalid-5",
                                             decision_revision=6))
        reopened.authorize_limits(**dict(first, approval_ref="fresh",
                                         decision_revision=7))
        reopened.reserve("allowed", 1, now=LAUNCH)

    def test_rejected_reference_cannot_authorize_a_newer_revision(self):
        import sqlite3
        first = dict(initial_cents=5000, first_week_cents=3000,
                     monthly_cents=5000, approval_ref="allow",
                     decision_revision=1, now=LAUNCH)
        self.ledger.authorize_limits(**first)
        denied = dict(first, monthly_cents=30000, approval_ref="denied",
                      decision_revision=3)
        with self.assertRaisesRegex(FinanceError, "cleared cash break-even"):
            self.ledger.authorize_limits(**denied)
        # Simulate an older journal where only the revision row exists.
        with sqlite3.connect(self.path) as connection:
            connection.execute("DELETE FROM rejected_budget_references")
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "reference already used"):
            reopened.authorize_limits(**dict(first, approval_ref="denied",
                                             decision_revision=5))
        with self.assertRaisesRegex(FinanceError, "stale"):
            reopened.authorize_limits(**dict(first, approval_ref="intermediate",
                                             decision_revision=4))
        reopened.authorize_limits(**first)
        self.assertTrue(reopened.report(now=LAUNCH)["paid_work_frozen"])
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("blocked", 1, now=LAUNCH)
        reopened.authorize_limits(**dict(first, approval_ref="fresh",
                                         decision_revision=6))
        reopened.reserve("allowed", 1, now=LAUNCH)

    def test_same_revision_conflict_reference_is_not_reusable(self):
        first = dict(initial_cents=5000, first_week_cents=3000,
                     monthly_cents=5000, approval_ref="allow",
                     decision_revision=1, now=LAUNCH)
        self.ledger.authorize_limits(**first)
        with self.assertRaisesRegex(FinanceError, "conflicting current"):
            self.ledger.authorize_limits(**dict(first, approval_ref="conflict"))
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "reference already used"):
            reopened.authorize_limits(**dict(first, approval_ref="conflict",
                                             decision_revision=2))
        self.assertTrue(reopened.report(now=LAUNCH)["paid_work_frozen"])
        reopened.authorize_limits(**dict(first, approval_ref="fresh",
                                         decision_revision=3))
        reopened.reserve("allowed", 1, now=LAUNCH)

    def test_rejected_first_versioned_decision_blocks_legacy_authority(self):
        self.authorize()
        with self.assertRaisesRegex(FinanceError, "cleared cash break-even"):
            self.ledger.authorize_limits(initial_cents=5000, first_week_cents=3000,
                monthly_cents=30000, approval_ref="blocked", decision_revision=7, now=LAUNCH)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "revision required"):
            reopened.authorize_limits(initial_cents=5000, first_week_cents=3000,
                monthly_cents=5000, approval_ref="legacy", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("blocked", 1, now=LAUNCH)

    def test_ordered_owner_decision_rejects_delayed_raise_and_legacy_bypass(self):
        later = LAUNCH + timedelta(hours=2)
        self.authorize()
        self.ledger.authorize_limits(initial_cents=0, first_week_cents=0,
            monthly_cents=0, approval_ref="stop", decision_revision=2, now=later)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        # The older decision arrives later, so receipt time cannot order it.
        for revision, message in ((1, "stale"), (None, "revision required")):
            with self.assertRaisesRegex(FinanceError, message):
                reopened.authorize_limits(initial_cents=5000, first_week_cents=3000,
                    monthly_cents=5000, approval_ref="delayed", decision_revision=revision,
                    now=later + timedelta(hours=1))
        self.authorize()  # exact legacy replay is nonmutating
        reopened.authorize_limits(initial_cents=0, first_week_cents=0,
            monthly_cents=0, approval_ref="stop", decision_revision=2, now=later)
        self.assertEqual(reopened.report(now=later)["limits"]["monthly_cents"], 0)
        with self.assertRaises(FinanceError):
            reopened.reserve("blocked", 1, now=later)

    def test_conflicting_current_revision_freezes_and_replay_does_not_clear(self):
        kwargs = dict(initial_cents=5000, first_week_cents=3000, monthly_cents=5000,
                      approval_ref="allow", decision_revision=1, now=LAUNCH)
        self.ledger.authorize_limits(**kwargs)
        with self.assertRaisesRegex(FinanceError, "conflicting current"):
            self.ledger.authorize_limits(initial_cents=0, first_week_cents=0,
                monthly_cents=0, approval_ref="ambiguous-stop", decision_revision=1,
                now=LAUNCH)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        reopened.authorize_limits(**kwargs)
        self.assertTrue(reopened.report(now=LAUNCH)["paid_work_frozen"])
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("blocked", 1, now=LAUNCH)
        reopened.authorize_limits(**dict(kwargs, approval_ref="resolved", decision_revision=2))
        reopened.reserve("new", 1, now=LAUNCH)

    def test_ordered_stop_serializes_with_stale_raise_and_reservation(self):
        self.ledger.authorize_limits(initial_cents=0, first_week_cents=0,
            monthly_cents=0, approval_ref="stop", decision_revision=2, now=LAUNCH)

        def attempt(index):
            reopened = FinanceLedger(self.path, launch_at=LAUNCH)
            if index % 2:
                with self.assertRaisesRegex(FinanceError, "stale"):
                    reopened.authorize_limits(initial_cents=5000, first_week_cents=3000,
                        monthly_cents=5000, approval_ref="older", decision_revision=1,
                        now=LAUNCH)
            else:
                with self.assertRaises(FinanceError):
                    reopened.reserve(f"blocked-{index}", 1, now=LAUNCH)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(attempt, range(8)))
        self.assertEqual(self.ledger.report(now=LAUNCH)["reserved_cents"], 0)
        self.assertEqual(self.ledger.report(now=LAUNCH)["limits"]["monthly_cents"], 0)

    def test_backdated_legacy_approval_rejected(self):
        self.ledger.authorize_limits(initial_cents=0, first_week_cents=0,
            monthly_cents=0, approval_ref="stop", now=LAUNCH + timedelta(hours=2))
        with self.assertRaisesRegex(FinanceError, "backdated"):
            self.authorize()
        self.assertEqual(self.ledger.report(now=LAUNCH)["limits"]["monthly_cents"], 0)

    def test_default_denies_paid_work_and_mock_reservations_replay(self):
        with self.assertRaisesRegex(FinanceError, "initial risk"):
            self.ledger.reserve("paid", 1, now=LAUNCH)
        self.ledger.reserve("free", 0, now=LAUNCH)
        self.ledger.reserve("free", 0, now=LAUNCH)
        self.ledger.resolve("free", expense_cents=0, now=LAUNCH, evidence="complete")
        self.ledger.resolve("free", expense_cents=0, now=LAUNCH, evidence="complete")
        with self.assertRaisesRegex(FinanceError, "different amount"):
            self.ledger.reserve("free", 1, now=LAUNCH)

    def test_concurrent_reservations_cannot_breach_week_one_limit(self):
        self.authorize()

        def attempt(index):
            try:
                self.ledger.reserve(f"job-{index}", 500, now=LAUNCH)
            except FinanceError as error:
                return str(error)
            return "accepted"

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(attempt, range(12)))
        self.assertEqual(results.count("accepted"), 6)
        self.assertEqual(results.count("first-week limit exceeded"), 6)
        self.assertEqual(self.ledger.report(now=LAUNCH)["reserved_cents"], 3_000)

    def test_unresolved_reservation_carries_into_new_month_and_reopen(self):
        self.authorize(monthly=2_000)
        self.ledger.reserve("november", 1_500, now=LAUNCH)
        now = LAUNCH + timedelta(days=35)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "monthly limit"):
            reopened.reserve("later", 501, now=now)
        reopened.reserve("later", 500, now=now)
        self.assertEqual(reopened.report(now=now)["monthly_exposure_cents"], 2_000)
        with self.assertRaisesRegex(FinanceError, "launch date conflicts"):
            FinanceLedger(self.path, launch_at=now)

    def test_clearing_old_reservation_does_not_release_current_month_expense(self):
        self.authorize(monthly=2_000)
        self.ledger.reserve("old", 1_500, now=LAUNCH)
        now = LAUNCH + timedelta(days=35)
        self.ledger.resolve("old", expense_cents=1_500, now=now, evidence="invoice")
        with self.assertRaisesRegex(FinanceError, "monthly limit"):
            self.ledger.reserve("new", 501, now=now)

    def test_same_bank_evidence_cannot_increment_cash_under_new_key(self):
        self.ledger.record_event("first", "cash", 1_000, now=LAUNCH, evidence="bank-1")
        with self.assertRaisesRegex(FinanceError, "already recorded"):
            self.ledger.record_event("second", "cash", 1_000, now=LAUNCH, evidence="bank-1")
        self.assertEqual(self.ledger.report(now=LAUNCH)["received_cash_cents"], 1_000)

    def test_first_week_and_initial_risk_use_confirmed_expense_and_open_holds(self):
        self.authorize(monthly=5_000)
        self.ledger.reserve("a", 3_000, now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "exceeds the reservation"):
            self.ledger.resolve("a", expense_cents=3_001, now=LAUNCH, evidence="invoice")
        self.ledger.resolve("a", expense_cents=2_400, now=LAUNCH, evidence="invoice")
        self.ledger.reserve("b", 600, now=LAUNCH)
        next_week = LAUNCH + timedelta(days=7)
        self.ledger.reserve("next-week", 2_000, now=next_week)
        with self.assertRaisesRegex(FinanceError, "initial risk"):
            self.ledger.reserve("extra", 1, now=next_week)
        report = self.ledger.report(now=next_week)
        self.assertEqual(report["first_week_exposure_cents"], 3_000)
        self.assertEqual(report["peak_risk_cents"], 5_000)

    def test_accounting_distinguishes_accrual_approval_and_cash_and_replays(self):
        self.authorize()
        self.ledger.reserve("work", 400, now=LAUNCH)
        self.ledger.resolve("work", expense_cents=300, now=LAUNCH,
                            evidence="invoice", paid=False)
        for event in (("estimate", 2_000), ("approval", 1_800), ("cash", 1_500)):
            kind, cents = event
            for _ in range(2):
                self.ledger.record_event(kind, kind, cents, now=LAUNCH, evidence="statement")
        report = self.ledger.report(now=LAUNCH)
        self.assertEqual(report["estimated_cents"], 2_000)
        self.assertEqual(report["approved_cents"], 1_800)
        self.assertEqual(report["received_cash_cents"], 1_500)
        self.assertEqual(report["expenses_cents"], 300)
        self.assertEqual(report["cash_paid_cents"], 0)
        self.assertEqual(report["outstanding_cents"], 300)
        self.ledger.pay_expense("work", now=LAUNCH, evidence="bank")
        self.ledger.pay_expense("work", now=LAUNCH, evidence="bank")
        report = self.ledger.report(now=LAUNCH)
        self.assertEqual(report["net_cash_cents"], 1_200)
        self.assertEqual(report["outstanding_cents"], 0)
        with self.assertRaisesRegex(FinanceError, "different payload"):
            self.ledger.record_event("cash", "cash", 1_501, now=LAUNCH, evidence="bank")

    def test_full_monthly_unlock_needs_cash_coverage_and_new_approval_after_reversal(self):
        self.authorize()
        self.ledger.reserve("work", 200, now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "cash break-even"):
            self.authorize(monthly=30_000, reference="unlock")
        self.ledger.record_event("cash", "cash", 100, now=LAUNCH, evidence="bank")
        self.ledger.record_earned_allocation("cash", order_ref="order-1",
            acceptance_evidence="accept-1", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "coverage"):
            self.authorize(monthly=30_000, reference="unlock")
        self.ledger.resolve("work", expense_cents=100, now=LAUNCH, evidence="invoice")
        self.authorize(monthly=30_000, reference="unlock")
        self.ledger.record_event("refund", "reversal", 100, now=LAUNCH,
                                 evidence="bank-reversal", reverses="cash")
        self.assertTrue(self.ledger.report(now=LAUNCH)["paid_work_frozen"])
        with self.assertRaisesRegex(FinanceError, "exceeds remaining"):
            self.ledger.record_event("extra", "reversal", 1, now=LAUNCH,
                                     evidence="another-reversal", reverses="cash")
        self.ledger.record_event("recovery", "cash", 101, now=LAUNCH, evidence="new-bank")
        self.ledger.record_earned_allocation("recovery", order_ref="order-2",
            acceptance_evidence="accept-2", now=LAUNCH)
        self.authorize(monthly=30_000, reference="unlock")
        with self.assertRaisesRegex(FinanceError, "frozen"):
            self.ledger.reserve("new", 1, now=LAUNCH)
        self.authorize(monthly=30_000, reference="new-unlock")
        self.ledger.reserve("new", 1, now=LAUNCH)

    def test_receipts_do_not_replenish_cumulative_authority(self):
        self.authorize()
        self.ledger.reserve("week-one", 3_000, now=LAUNCH)
        self.ledger.resolve("week-one", expense_cents=3_000, now=LAUNCH, evidence="invoice-1")
        self.ledger.record_event("receipt", "cash", 10_000, now=LAUNCH, evidence="bank-1")
        later = LAUNCH + timedelta(days=35)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        reopened.reserve("later", 2_000, now=later)
        with self.assertRaisesRegex(FinanceError, "cumulative spending cap"):
            reopened.reserve("over", 1, now=later)

    def test_intermediate_monthly_increase_requires_cash_and_owner_approval(self):
        self.authorize()
        for monthly in (5_001, 10_000, 29_999):
            with self.subTest(monthly=monthly):
                with self.assertRaisesRegex(FinanceError, "cash break-even"):
                    self.authorize(monthly=monthly, reference=f"unlock-{monthly}")
        self.ledger.reserve("unpaid", 200, now=LAUNCH)
        self.ledger.resolve("unpaid", expense_cents=200, now=LAUNCH,
                            evidence="invoice", paid=False)
        self.ledger.record_event("receipt", "cash", 100, now=LAUNCH, evidence="bank")
        self.assertFalse(self.ledger.report(now=LAUNCH)["verified_cash_break_even"])
        with self.assertRaisesRegex(FinanceError, "cash break-even"):
            self.authorize(monthly=10_000, reference="unlock")
        self.ledger.record_event("more", "cash", 100, now=LAUNCH, evidence="bank-2")
        self.ledger.record_earned_allocation("receipt", order_ref="order-1",
            acceptance_evidence="accept-1", now=LAUNCH)
        self.ledger.record_earned_allocation("more", order_ref="order-2",
            acceptance_evidence="accept-2", now=LAUNCH)
        self.authorize(monthly=10_000, reference="unlock")
        self.ledger.record_event("refund", "reversal", 100, now=LAUNCH,
                                 evidence="reversal", reverses="receipt")
        self.assertTrue(self.ledger.report(now=LAUNCH)["paid_work_frozen"])
        with self.assertRaisesRegex(FinanceError, "frozen"):
            self.ledger.reserve("blocked", 1, now=LAUNCH)

    def test_prepaid_cash_is_not_earned_and_cannot_unlock_on_restart(self):
        self.authorize()
        self.ledger.reserve("work", 2000, now=LAUNCH)
        self.ledger.record_event("deposit", "cash", 7500, now=LAUNCH, evidence="bank")
        ledger = FinanceLedger(self.path, launch_at=LAUNCH)
        report = ledger.report(now=LAUNCH)
        self.assertEqual(report["received_cash_cents"], 7500)
        self.assertEqual(report["earned_cleared_cash_cents"], 0)
        self.assertEqual(report["unclassified_cleared_cash_cents"], 7500)
        self.assertFalse(report["verified_cash_break_even"])
        with self.assertRaisesRegex(FinanceError, "cash break-even"):
            ledger.authorize_limits(initial_cents=5000, first_week_cents=3000,
                monthly_cents=30000, approval_ref="unlock", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "cleared receipt"):
            ledger.record_earned_allocation("unsettled", order_ref="order",
                acceptance_evidence="accepted", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "not fulfillment"):
            ledger.record_earned_allocation("deposit", order_ref="order",
                acceptance_evidence="bank", now=LAUNCH)
        ledger.record_earned_allocation("deposit", order_ref="order",
            acceptance_evidence="accepted", now=LAUNCH)
        self.assertTrue(ledger.report(now=LAUNCH)["verified_cash_break_even"])
        self.assertEqual(ledger.report(now=LAUNCH)["limits"]["monthly_cents"], 5000)

    def test_earned_allocation_unique_replay_and_reversal_coverage(self):
        self.authorize()
        for key in ("a", "b"):
            self.ledger.record_event(key, "cash", 100, now=LAUNCH, evidence=f"bank-{key}")
        def accept(_):
            self.ledger.record_earned_allocation("a", order_ref="order",
                acceptance_evidence="accepted", now=LAUNCH)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(accept, range(8)))
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            self.ledger.record_earned_allocation("b", order_ref="order",
                acceptance_evidence="another", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            self.ledger.record_earned_allocation("b", order_ref="another",
                acceptance_evidence="accepted", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "different evidence"):
            self.ledger.record_earned_allocation("a", order_ref="changed",
                acceptance_evidence="changed", now=LAUNCH)
        self.authorize(monthly=30000, reference="unlock")
        with self.assertRaisesRegex(FinanceError, "coverage"):
            self.ledger.reserve("too-much", 101, now=LAUNCH)
        self.ledger.reserve("covered", 100, now=LAUNCH)
        self.ledger.record_event("refund", "reversal", 1, now=LAUNCH,
            evidence="refund-bank", reverses="a")
        report = self.ledger.report(now=LAUNCH)
        self.assertEqual(report["earned_cleared_cash_cents"], 99)
        self.assertEqual(report["unclassified_cleared_cash_cents"], 100)
        self.assertFalse(report["verified_cash_break_even"])
        self.assertTrue(report["paid_work_frozen"])

    def test_rejects_limit_increases_above_hard_ceilings(self):
        for fields in (
            {"initial_cents": 5_001},
            {"first_week_cents": 3_001},
            {"monthly_cents": 30_001},
            {"monthly_cents": True},
        ):
            with self.subTest(fields=fields):
                limits = dict(initial_cents=5_000, first_week_cents=3_000, monthly_cents=5_000)
                limits.update(fields)
                with self.assertRaises(FinanceError):
                    self.ledger.authorize_limits(**limits, approval_ref="owner", now=LAUNCH)



    def test_expense_overrun_accrues_full_liability_and_freezes(self):
        self.authorize()
        self.ledger.reserve("work", 5, now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "exceeds the reservation"):
            self.ledger.resolve("work", expense_cents=6, now=LAUNCH,
                                evidence="synthetic-untrusted")
        self.assertEqual(self.ledger.report(now=LAUNCH)["reserved_cents"], 5)
        self.ledger.record_expense_overrun("work", actual_cents=6, now=LAUNCH,
                                           evidence="synthetic-expense-1")
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        reopened.record_expense_overrun("work", actual_cents=6, now=LAUNCH,
                                        evidence="synthetic-expense-1")
        report = reopened.report(now=LAUNCH)
        self.assertEqual(report["expenses_cents"], 6)
        self.assertEqual(report["unpaid_expense_cents"], 6)
        self.assertEqual(report["outstanding_cents"], 6)
        self.assertEqual(report["cash_paid_cents"], 0)
        self.assertEqual(report["overrun_excess_cents"], 1)
        self.assertEqual(report["unreviewed_overrun_count"], 1)
        self.assertEqual(report["first_week_exposure_cents"], 6)
        self.assertEqual(report["peak_risk_cents"], 6)
        self.assertTrue(report["paid_work_frozen"])
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("other", 1, now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "incident reconciliation"):
            reopened.authorize_limits(initial_cents=5000, first_week_cents=3000,
                                      monthly_cents=5000, approval_ref="new", now=LAUNCH)
        reopened.record_event("synthetic-receipt", "cash", 10, now=LAUNCH,
                              evidence="synthetic-bank")
        self.assertFalse(reopened.report(now=LAUNCH)["verified_cash_break_even"])

    def test_overrun_replay_conflict_and_evidence_reuse(self):
        self.authorize()
        for key in ("a", "b"):
            self.ledger.reserve(key, 5, now=LAUNCH)
        def observe(_):
            self.ledger.record_expense_overrun("a", actual_cents=6, now=LAUNCH,
                                               evidence="synthetic-allocation")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(observe, range(8)))
        with self.assertRaisesRegex(FinanceError, "different evidence"):
            self.ledger.record_expense_overrun("a", actual_cents=7, now=LAUNCH,
                                               evidence="synthetic-allocation")
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            self.ledger.record_expense_overrun("b", actual_cents=6, now=LAUNCH,
                                               evidence="synthetic-allocation")
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            self.ledger.resolve("b", expense_cents=5, now=LAUNCH,
                                evidence="synthetic-allocation")
        with self.assertRaisesRegex(FinanceError, "not cleared payment"):
            self.ledger.pay_expense("a", now=LAUNCH, evidence="synthetic-allocation")
        report = self.ledger.report(now=LAUNCH)
        self.assertEqual(report["unreviewed_overrun_count"], 1)
        self.assertEqual(report["reserved_cents"], 5)
        self.assertEqual(report["outstanding_cents"], 11)
        self.assertEqual(report["cash_paid_cents"], 0)

    def test_overrun_non_overrun_and_missing_reservation_rejected(self):
        self.authorize()
        self.ledger.reserve("work", 5, now=LAUNCH)
        for key, actual in (("work", 5), ("missing", 6)):
            with self.assertRaises(FinanceError):
                self.ledger.record_expense_overrun(key, actual_cents=actual, now=LAUNCH,
                                                   evidence="synthetic-expense")
        report = self.ledger.report(now=LAUNCH)
        self.assertEqual(report["reserved_cents"], 5)
        self.assertFalse(report["paid_work_frozen"])
        self.assertEqual(report["unreviewed_overrun_count"], 0)


    def test_expense_allocation_reuse_across_reservations(self):
        self.authorize()
        for key in ("a", "b"):
            self.ledger.reserve(key, 100, now=LAUNCH)
        self.ledger.resolve("a", expense_cents=50, now=LAUNCH,
                            evidence="allocation-a", paid=False)
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            self.ledger.resolve("b", expense_cents=50, now=LAUNCH,
                                evidence="allocation-a")
        with self.assertRaisesRegex(FinanceError, "not cleared payment"):
            self.ledger.pay_expense("a", now=LAUNCH, evidence="allocation-a")
        self.ledger.pay_expense("a", now=LAUNCH, evidence="payment-a")
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            self.ledger.resolve("b", expense_cents=50, now=LAUNCH,
                                evidence="payment-a")
        self.ledger.resolve("b", expense_cents=50, now=LAUNCH,
                            evidence="allocation-b", paid=False)
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            reopened.pay_expense("b", now=LAUNCH, evidence="payment-a")
        with self.assertRaisesRegex(FinanceError, "already allocated"):
            reopened.pay_expense("b", now=LAUNCH, evidence="allocation-a")
        report = reopened.report(now=LAUNCH)
        self.assertEqual(report["cash_paid_cents"], 50)
        self.assertEqual(report["unpaid_expense_cents"], 50)
        reopened.pay_expense("b", now=LAUNCH, evidence="payment-b")
        reopened.pay_expense("b", now=LAUNCH, evidence="payment-b")
        self.assertEqual(reopened.report(now=LAUNCH)["cash_paid_cents"], 100)

    def test_concurrent_expense_allocation_claims_only_one_reservation(self):
        self.authorize()
        for key in ("a", "b"):
            self.ledger.reserve(key, 100, now=LAUNCH)

        def attempt(key):
            try:
                self.ledger.resolve(key, expense_cents=50, now=LAUNCH,
                                    evidence="one-cleared-allocation")
            except FinanceError as error:
                self.assertIn("already allocated", str(error))
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(attempt, ("a", "b"))), 1)
        report = self.ledger.report(now=LAUNCH)
        self.assertEqual(report["cash_paid_cents"], 50)
        self.assertEqual(report["expenses_cents"], 50)
        self.assertEqual(report["reserved_cents"], 100)

    def test_legacy_duplicate_allocations_hold_without_rewriting_history(self):
        self.authorize()
        for key in ("a", "b"):
            self.ledger.reserve(key, 100, now=LAUNCH)
        self.ledger.resolve("a", expense_cents=50, now=LAUNCH, evidence="allocation-a")
        self.ledger.resolve("b", expense_cents=50, now=LAUNCH,
                            evidence="allocation-b", paid=False)
        self.ledger.record_event("receipt", "cash", 500, now=LAUNCH, evidence="bank-receipt")
        # A historical directly paid row legitimately shares both evidence columns.
        self.assertEqual(self.ledger.report(now=LAUNCH)["legacy_expense_allocation_conflict_count"], 0)
        # Seed a pre-deduplication database, not a live provider event.
        with self.ledger._write() as connection:
            connection.execute("UPDATE reservations SET resolution_evidence = ? WHERE key = ?",
                               ("allocation-a", "b"))
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        report = reopened.report(now=LAUNCH)
        self.assertEqual(report["legacy_expense_allocation_conflict_count"], 1)
        self.assertFalse(report["verified_cash_break_even"])
        self.assertTrue(report["paid_work_frozen"])
        self.assertEqual(report["expenses_cents"], 100)
        self.assertEqual(report["cash_paid_cents"], 50)
        for monthly in (5_000, 30_000):
            with self.assertRaisesRegex(FinanceError, "historical expense allocation"):
                reopened.authorize_limits(initial_cents=5_000, first_week_cents=3_000,
                                          monthly_cents=monthly,
                                          approval_ref=f"new-{monthly}", now=LAUNCH)
        with self.assertRaisesRegex(FinanceError, "historical expense allocation"):
            reopened.reserve("blocked", 1, now=LAUNCH)
        self.assertEqual(reopened.report(now=LAUNCH)["reserved_cents"], 0)

    def test_legacy_accrual_reused_as_payment_holds(self):
        self.authorize()
        self.ledger.reserve("a", 100, now=LAUNCH)
        self.ledger.resolve("a", expense_cents=50, now=LAUNCH,
                            evidence="accrual", paid=False)
        self.ledger.pay_expense("a", now=LAUNCH, evidence="payment")
        with self.ledger._write() as connection:
            connection.execute("UPDATE reservations SET payment_evidence = ? WHERE key = ?",
                               ("accrual", "a"))
        report = FinanceLedger(self.path, launch_at=LAUNCH).report(now=LAUNCH)
        self.assertEqual(report["legacy_expense_allocation_conflict_count"], 1)
        self.assertTrue(report["paid_work_frozen"])
        self.assertFalse(report["verified_cash_break_even"])



    def test_trailing_week_prepayment_target_is_not_earned_or_budget_authority(self):
        self.authorize()
        self.ledger.record_event("synthetic-prepayment", "cash", 7500,
                                 now=LAUNCH, evidence="synthetic-bank-credit")
        weekly = self.ledger.trailing_week(now=LAUNCH)
        self.assertEqual(weekly["metric_basis"], "recorded_cash_flow_only")
        self.assertTrue(weekly["meets_daily_cash_flow_target"])
        self.assertTrue(weekly["meets_daily_cash_target"])
        self.assertFalse(weekly["authorizes_budget_expansion"])
        self.assertFalse(self.ledger.report(now=LAUNCH)["verified_cash_break_even"])
        with self.assertRaisesRegex(FinanceError, "cash break-even"):
            self.authorize(monthly=30000, reference="synthetic-expansion")
        later = LAUNCH + timedelta(days=1)
        self.ledger.record_event("synthetic-refund", "reversal", 1000,
                                 now=later, evidence="synthetic-bank-debit",
                                 reverses="synthetic-prepayment")
        reversed_week = self.ledger.trailing_week(now=later)
        self.assertEqual(reversed_week["net_cash_cents"], 6500)
        self.assertFalse(reversed_week["meets_daily_cash_flow_target"])
        self.assertFalse(reversed_week["authorizes_budget_expansion"])



    def test_late_expense_after_paid_original_and_exhausted_cap(self):
        self.authorize()
        self.ledger.reserve("original", 100, now=LAUNCH)
        self.ledger.resolve("original", expense_cents=100, now=LAUNCH,
                            evidence="original-paid")
        self.ledger.reserve("other", 2900, now=LAUNCH)
        later = LAUNCH + timedelta(days=1)
        def observe(_):
            self.ledger.record_late_expense("original", "late", incremental_cents=1500,
                                            now=later, evidence="late-accrual")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(observe, range(8)))
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        reopened.record_late_expense("original", "late", incremental_cents=1500,
                                     now=later, evidence="late-accrual")
        report = reopened.report(now=later)
        self.assertEqual(report["expenses_cents"], 1600)
        self.assertEqual(report["cash_paid_cents"], 100)
        self.assertEqual(report["unpaid_expense_cents"], 1500)
        self.assertEqual(report["first_week_exposure_cents"], 4500)
        self.assertEqual(report["unreviewed_overrun_count"], 1)
        self.assertTrue(report["paid_work_frozen"])
        with reopened._write() as connection:
            original = connection.execute(
                "SELECT expense_cents, payment_evidence FROM reservations WHERE key = 'original'"
            ).fetchone()
            self.assertEqual(tuple(original), (100, "original-paid"))
        with self.assertRaisesRegex(FinanceError, "frozen"):
            reopened.reserve("blocked", 1, now=later)
        with self.assertRaisesRegex(FinanceError, "not cleared payment"):
            reopened.pay_expense("late", now=later, evidence="late-accrual")
        reopened.pay_expense("late", now=later, evidence="late-paid")
        reopened.pay_expense("late", now=later, evidence="late-paid")
        report = reopened.report(now=later)
        self.assertEqual(report["cash_paid_cents"], 1600)
        self.assertEqual(report["unpaid_expense_cents"], 0)
        self.assertTrue(report["paid_work_frozen"])
        self.assertFalse(report["verified_cash_break_even"])

    def test_late_expense_rejects_aliases_conflicts_and_unresolved_original(self):
        self.authorize()
        for key in ("a", "b", "open"):
            self.ledger.reserve(key, 100, now=LAUNCH)
        for key in ("a", "b"):
            self.ledger.resolve(key, expense_cents=100, now=LAUNCH,
                                evidence="paid-" + key)
        self.ledger.record_late_expense("a", "late", incremental_cents=1500,
                                         now=LAUNCH, evidence="late-accrual")
        for parent, key, cents, evidence in (
            ("b", "late", 1500, "late-accrual"),
            ("a", "late", 1501, "late-accrual"),
            ("a", "alias", 1500, "late-accrual"),
            ("a", "b", 1500, "new"),
            ("a", "new", 1500, "paid-b"),
            ("open", "new", 1500, "new"),
            ("late", "new", 1500, "new"),
            ("missing", "new", 1500, "new"),
        ):
            with self.subTest(parent=parent, key=key, evidence=evidence):
                with self.assertRaises(FinanceError):
                    self.ledger.record_late_expense(parent, key, incremental_cents=cents,
                                                     now=LAUNCH, evidence=evidence)
        self.assertEqual(self.ledger.report(now=LAUNCH)["expenses_cents"], 1700)
        self.assertEqual(self.ledger.report(now=LAUNCH)["unreviewed_overrun_count"], 1)

    def test_late_expense_cross_period_commitment_cohort_and_cash(self):
        self.authorize()
        self.ledger.reserve("original", 100, now=LAUNCH)
        self.ledger.resolve("original", expense_cents=100, now=LAUNCH,
                            evidence="original-paid")
        self.ledger.reserve("other", 2900, now=LAUNCH)
        later = LAUNCH + timedelta(hours=169)
        self.ledger.record_late_expense("original", "late", incremental_cents=1500,
                                        now=later, evidence="late-accrual")
        reopened = FinanceLedger(self.path, launch_at=LAUNCH)
        paid_at = later + timedelta(hours=1)
        reopened.record_late_expense("original", "late", incremental_cents=1500,
                                     now=paid_at, evidence="late-accrual")
        report = reopened.report(now=paid_at)
        self.assertEqual(report["first_week_exposure_cents"], 4500)
        self.assertEqual(report["first_week_observation_cohort_exposure_cents"], 3000)
        self.assertEqual(report["monthly_commitment_cohort_exposure_cents"],
                         {"2026-11": 4500})
        self.assertEqual(report["monthly_exposure_cents"], 4400)
        self.assertEqual(report["expenses_cents"], 1600)
        self.assertEqual(report["cash_paid_cents"], 100)
        self.assertTrue(report["paid_work_frozen"])
        week = reopened.trailing_week(now=paid_at)
        self.assertEqual(week["expenses_cents"], 1500)
        self.assertEqual(week["net_cash_cents"], 0)
        reopened.pay_expense("late", now=paid_at, evidence="late-paid")
        reopened.pay_expense("late", now=paid_at, evidence="late-paid")
        report = reopened.report(now=paid_at)
        self.assertEqual(report["first_week_exposure_cents"], 4500)
        self.assertEqual(report["monthly_commitment_cohort_exposure_cents"],
                         {"2026-11": 4500})
        self.assertEqual(report["monthly_exposure_cents"], 4400)
        self.assertEqual(report["expenses_cents"], 1600)
        self.assertEqual(report["cash_paid_cents"], 1600)
        self.assertTrue(report["paid_work_frozen"])
        self.assertFalse(report["verified_cash_break_even"])
        self.assertEqual(reopened.trailing_week(now=paid_at)["net_cash_cents"], -1500)
        with reopened._write() as connection:
            row = connection.execute(
                "SELECT reserved_at, resolved_at, paid_at FROM reservations WHERE key = 'late'"
            ).fetchone()
            self.assertEqual(tuple(row), (
                later.isoformat(timespec="microseconds"),
                later.isoformat(timespec="microseconds"),
                paid_at.isoformat(timespec="microseconds")))
            original = connection.execute(
                "SELECT reserved_at, resolved_at, paid_at FROM reservations WHERE key = 'original'"
            ).fetchone()
            self.assertEqual(tuple(original), (LAUNCH.isoformat(timespec="microseconds"),) * 3)


if __name__ == "__main__":
    unittest.main()
