"""Cross-stack synthetic smoke test, NOT an atomic or authenticated release gate."""
import unittest
import test_pilot_checkout_dispatch as dispatch_fixture
import test_payout_batch_evidence as payout_fixture

from aame.pilot_approval_evidence import record_approval, read_current_approval, hold_order
from aame.pilot_checkout_binding import bind_session
from aame.checkout_evidence import ExpectedCheckout
from aame.capture_evidence import inspect_capture


class PilotCrossStackSmokeTests(unittest.TestCase):
    def test_exact_order_origin_capture_and_payout_remain_non_authoritative(self):
        import time
        dispatch = dispatch_fixture.CheckoutDispatchTests()
        dispatch.setUp(approved=False)
        self.addCleanup(dispatch.doCleanups)
        payout = payout_fixture.PayoutBatchTests()
        payout.setUp()
        descriptor = dispatch.binding["descriptor"]
        now = int(time.time())
        approval = record_approval(
            dispatch.db, "order", plan_sha256=descriptor["plan_sha256"],
            evidence_ref="synthetic_proof", approver_ref="synthetic_customer",
            approved_at=now, expires_at=now + 600)
        self.assertFalse(approval["authentication_verified"])
        self.assertEqual(approval, read_current_approval(dispatch.db, "order"))
        claim = dispatch.claim()
        self.assertTrue(claim["claimed"])
        self.assertFalse(dispatch.claim()["claimed"])
        with self.assertRaises(ValueError):
            dispatch.require("cs_fixture")
        dispatch.origin(claim["request_sha256"])
        dispatch.require("cs_fixture")
        session = dict(payout.session, metadata={
            "aame_plan_sha256": descriptor["plan_sha256"],
            "aame_attempt_ref": dispatch.binding["attempt_ref"]})
        bound = bind_session(dispatch.db, "order", session,
                             retrieved_account_ref="fixture", live=False)
        expected = ExpectedCheckout(
            descriptor["order_ref"], bound["session_id"],
            descriptor["account_ref"], descriptor["amount_cents"], descriptor["live"])
        captured = inspect_capture(
            expected=expected, session=session, intent=payout.intent,
            charge=payout.charge, refunds=payout.refunds, disputes=payout.disputes,
            retrieved_account_ref="fixture")
        self.assertEqual(captured["capture_screen"], "test_snapshot_clear")
        result = payout.inspect(expected=expected, session=session,
                                retrieved_account_ref="fixture")
        self.assertEqual(result["pilot_net_candidate_cents"], 7250)
        for evidence in (approval, claim, bound, captured, result):
            for flag in ("cash_verified", "fulfillment_authorized", "live_enabled"):
                self.assertIs(evidence[flag], False)
        self.assertFalse(result["bank_matched"])
        hold_order(dispatch.db, "order", cancellation_ref="synthetic_cancel")
        with self.assertRaises(ValueError):
            read_current_approval(dispatch.db, "order")
        self.assertFalse(dispatch.claim()["claimed"])
