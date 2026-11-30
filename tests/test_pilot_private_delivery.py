"""Synthetic one-shot private bundle claim tests; no transport or real cash."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
import unittest
from urllib.parse import urlencode

from aame.finance import FinanceLedger, FinanceError
from aame.pilot_preflight import _open, _canonical, _digest
from aame.pilot_checkout_binding import reserve_binding, bind_session
from aame.pilot_checkout_dispatch import claim_request, record_origin
from aame.pilot_approval_evidence import record_approval, hold_order
from aame.pilot_private_delivery import claim_delivery
import test_payout_batch_evidence as payout_fixture


class PrivateDeliveryClaimTests(unittest.TestCase):
    def setUp(self, count=3):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.db = Path(scratch.name) / "private.sqlite"
        self.ledger = FinanceLedger(self.db, launch_at=datetime(2000, 1, 1, tzinfo=timezone.utc))
        windows = [[0, 20000], [20000, 40000], [40000, 60000]][:count]
        amount = count * 2500
        plan = dict(schema=1, order_ref="order", currency="usd", amount_cents=amount,
                    count=count, destination_ref="private_fixture",
                    selection_mode="explicit_requested_windows", windows=windows)
        payload = _canonical(plan)
        with closing(_open(self.db)) as con, con:
            con.execute("INSERT INTO pilot_preflight VALUES (?,?,?)",
                        ("order", payload, _digest(payload)))
        binding = reserve_binding(self.db, "order", account_ref="fixture", live=False)
        self.now = int(time.time())
        record_approval(self.db, "order", plan_sha256=binding["descriptor"]["plan_sha256"],
            evidence_ref="synthetic_proof", approver_ref="synthetic_customer",
            approved_at=self.now, expires_at=self.now + 600)
        fields = {
            "mode": "payment",
            "adaptive_pricing[enabled]": "false",
            "payment_method_types[0]": "card",
            "client_reference_id": "order",
            "metadata[aame_plan_sha256]": binding["descriptor"]["plan_sha256"],
            "metadata[aame_attempt_ref]": binding["attempt_ref"],
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": str(amount),
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][product_data][name]": "Synthetic pilot",
            "success_url": "https://example.invalid/success",
            "cancel_url": "https://example.invalid/cancel",
        }
        checkout = claim_request(self.db, "order", account_ref="fixture", live=False,
            api_version="2025-02-24.acacia", body=urlencode(fields),
            ledger=self.ledger, worst_case_cents=0)
        record_origin(self.db, "order", account_ref="fixture", live=False,
            request_sha256=checkout["request_sha256"], session_id="cs_fixture")
        payout = payout_fixture.PayoutBatchTests()
        payout.setUp()
        session = dict(payout.session, amount_total=amount, metadata={
            "aame_plan_sha256": binding["descriptor"]["plan_sha256"],
            "aame_attempt_ref": binding["attempt_ref"]})
        bind_session(self.db, "order", session, retrieved_account_ref="fixture", live=False)
        self.args = dict(account_ref="fixture", live=False,
            destination_ref="private_fixture", capture_ref="synthetic_capture",
            retrieved_at=int(time.time()), session=session, intent=dict(payout.intent, amount=amount, amount_received=amount),
            charge=dict(payout.charge, amount=amount, amount_captured=amount), refunds=payout.refunds, disputes=payout.disputes,
            retrieved_account_ref="fixture", ledger=self.ledger, worst_case_cents=0,
            artifacts=[dict(window=w, sha256=str(i)*64) for i,w in enumerate(windows,1)])

    def claim(self, **changes):
        return claim_delivery(self.db, "order", **dict(self.args, **changes))

    def assert_no_delivery(self):
        with closing(_open(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM pilot_private_delivery").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM reservations WHERE key LIKE 'pilot-delivery:%'").fetchone()[0], 0)

    def test_concurrent_claim_and_restart_are_reconciliation_only(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.claim(), range(8)))
        self.assertEqual(sum(row["claimed"] for row in rows), 1)
        self.assertEqual(len({row["claim_sha256"] for row in rows}), 1)
        for key in ("live_enabled", "fulfillment_authorized", "delivery_verified", "cash_verified"):
            self.assertIs(rows[0][key], False)
        hold_order(self.db, "order", cancellation_ref="synthetic_cancel")
        self.assertFalse(self.claim()["claimed"])
        with self.assertRaisesRegex(ValueError, "claim changed"):
            self.claim(artifacts=[dict(a, sha256=str(i+4)*64)
                       for i,a in enumerate(self.args["artifacts"])])

    def test_invalid_scope_and_capture_never_claim(self):
        changes = [
            dict(destination_ref="different_private"),
            dict(artifacts=self.args["artifacts"][:2]),
            dict(artifacts=[self.args["artifacts"][0]]*3),
            dict(retrieved_at=int(time.time())-61),
            dict(retrieved_account_ref="wrong"),
            dict(charge=dict(self.args["charge"], disputed=True)),
            dict(refunds=dict(self.args["refunds"], data=[{"status":"pending"}])),
            dict(session=dict(self.args["session"], metadata={})),
        ]
        for change in changes:
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                self.claim(**change)
            self.assert_no_delivery()
        self.assertTrue(self.claim()["claimed"])

    def test_cancel_before_first_claim(self):
        hold_order(self.db, "order", cancellation_ref="synthetic_cancel")
        with self.assertRaisesRegex(ValueError, "irreversible local approval hold"):
            self.claim()
        self.assert_no_delivery()

    def test_budget_denial_and_atomic_reservation(self):
        with self.assertRaises(FinanceError):
            self.claim(worst_case_cents=1)
        self.assert_no_delivery()
        now = datetime.now(timezone.utc)
        self.ledger.authorize_limits(initial_cents=5, first_week_cents=5,
            monthly_cents=5, approval_ref="synthetic_owner", now=now)
        self.assertTrue(self.claim(worst_case_cents=5)["claimed"])
        self.assertFalse(self.claim(worst_case_cents=5)["claimed"])
        self.assertEqual(self.ledger.report(now=now)["reserved_cents"], 5)
        self.assertEqual(self.ledger.report(now=now)["received_cash_cents"], 0)
