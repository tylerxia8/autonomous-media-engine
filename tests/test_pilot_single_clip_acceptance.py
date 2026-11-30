"""Synthetic $25 single-window route; never a live offer or cash proof."""
from datetime import datetime, timezone
import time
import unittest

import test_pilot_private_delivery as fixture
from aame.pilot_delivery_receipt import record_completion, record_acceptance
from aame.pilot_preflight import load_plan


class SingleClipAcceptanceTests(unittest.TestCase):
    def test_single_clip_exact_amount_and_bundle_through_acceptance(self):
        pilot = fixture.PrivateDeliveryClaimTests()
        self.addCleanup(pilot.doCleanups)
        pilot.setUp(count=1)
        plan = load_plan(pilot.db, "order")["plan"]
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["amount_cents"], 2500)
        self.assertEqual(plan["windows"], [[0, 20000]])
        self.assertEqual(len(pilot.args["artifacts"]), 1)
        with self.assertRaises(ValueError):
            pilot.claim(session=dict(pilot.args["session"], amount_total=7500))
        with self.assertRaises(ValueError):
            pilot.claim(intent=dict(pilot.args["intent"], amount_received=7500))
        with self.assertRaises(ValueError):
            pilot.claim(artifacts=pilot.args["artifacts"] * 3)
        pilot.assert_no_delivery()
        claim = pilot.claim()
        self.assertTrue(claim["claimed"])
        self.assertFalse(pilot.claim()["claimed"])
        args = dict(claim_sha256=claim["claim_sha256"],
            operation_ref="fixture_single_operation", evidence_ref="fixture_single_completion",
            acl_evidence_ref="fixture_single_acl", destination_ref="private_fixture",
            artifacts=pilot.args["artifacts"], observed_at=int(time.time()),
            complete=True, recipient_only=True)
        with self.assertRaises(ValueError):
            record_completion(pilot.db, "order", **dict(args, artifacts=[]))
        receipt = record_completion(pilot.db, "order", **args)
        acceptance = record_acceptance(pilot.db, "order",
            completion_sha256=receipt["evidence_sha256"],
            claim_sha256=claim["claim_sha256"], evidence_ref="fixture_single_acceptance",
            approver_ref="synthetic_customer", accepted_at=int(time.time()))
        self.assertFalse(acceptance["record"]["live"])
        self.assertFalse(acceptance["cash_verified"])
        self.assertFalse(acceptance["earned_revenue"])
        self.assertFalse(acceptance["live_enabled"])
        report = pilot.ledger.report(now=datetime.now(timezone.utc))
        self.assertEqual(report["received_cash_cents"], 0)
        self.assertEqual(report["earned_cleared_cash_cents"], 0)
        self.assertFalse(report["verified_cash_break_even"])
