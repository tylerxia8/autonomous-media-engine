"""Offline checkout binding regressions. No network, real customer or payment."""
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
from aame.pilot_approval_evidence import record_approval
from aame.pilot_checkout_dispatch import claim_request, record_origin


class PilotCheckoutBindingTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.db = Path(scratch.name) / "private.sqlite"
        self.ledger = FinanceLedger(self.db, launch_at=datetime(2000, 1, 1, tzinfo=timezone.utc))
        for ref in ("order-a", "order-b", "order-c"):
            plan = {"schema": 1, "order_ref": ref, "currency": "usd",
                    "count": 3, "amount_cents": 7500, "windows": [[0,20000],
                    [20000,40000],[40000,60000]]}
            payload = _canonical(plan)
            with closing(_open(self.db)) as con, con:
                con.execute("INSERT INTO pilot_preflight VALUES(?,?,?)",
                            (ref, payload, _digest(payload)))
            now = int(time.time())
            record_approval(self.db, ref, plan_sha256=_digest(payload),
                            evidence_ref="proof_" + ref, approver_ref="fixture_customer",
                            approved_at=now, expires_at=now + 600)

    def reserve(self, ref="order-a", account="fixture-account", live=False):
        return reserve_binding(self.db, ref, account_ref=account, live=live)

    def session(self, ref="order-a", session_id="cs_fixture", intent="pi_fixture",
                account="fixture-account", live=False):
        reserved = self.reserve(ref, account, live)
        return {"object": "checkout.session", "id": session_id,
                "payment_intent": intent, "client_reference_id": ref,
                "livemode": live, "mode": "payment", "currency": "usd",
                "amount_total": 7500, "metadata": {
                    "aame_plan_sha256": reserved["descriptor"]["plan_sha256"],
                    "aame_attempt_ref": reserved["attempt_ref"]}}

    def claim(self, ref="order-a", account="fixture-account", live=False):
        reserved = self.reserve(ref, account, live)
        body = urlencode({
            "mode": "payment", "adaptive_pricing[enabled]": "false",
            "payment_method_types[0]": "card", "client_reference_id": ref,
            "metadata[aame_plan_sha256]": reserved["descriptor"]["plan_sha256"],
            "metadata[aame_attempt_ref]": reserved["attempt_ref"],
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": "7500",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][product_data][name]": "Synthetic pilot",
            "success_url": "https://example.invalid/success",
            "cancel_url": "https://example.invalid/cancel",
        })
        return claim_request(self.db, ref, account_ref=account, live=live,
                             api_version="2025-02-24.acacia", body=body,
                             ledger=self.ledger, worst_case_cents=0)

    def origin(self, ref="order-a", session_id="cs_fixture",
               account="fixture-account", live=False):
        claim = self.claim(ref, account, live)
        return record_origin(self.db, ref, account_ref=account, live=live,
                             request_sha256=claim["request_sha256"], session_id=session_id)

    def bind(self, session, ref="order-a", account="fixture-account", live=False):
        return bind_session(self.db, ref, session,
                            retrieved_account_ref=account, live=live)

    def test_restart_and_concurrent_reservation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.reserve(), range(8)))
        self.assertTrue(all(row == rows[0] for row in rows))
        self.assertEqual(self.reserve(), rows[0])
        for key in ("checkout_authorized", "fulfillment_authorized",
                    "live_enabled", "cash_verified"):
            self.assertFalse(rows[0][key])

    def test_account_environment_cannot_change(self):
        self.reserve()
        with self.assertRaises(ValueError):
            self.reserve(account="another-account")
        with self.assertRaises(ValueError):
            self.reserve(live=True)

    def test_same_amount_wrong_plan_or_attempt(self):
        self.origin()
        for key in ("aame_plan_sha256", "aame_attempt_ref"):
            session = self.session()
            session["metadata"][key] = "wrong"
            with self.assertRaises(ValueError):
                self.bind(session)
        self.assertIsNone(self.reserve()["session_id"])

    def test_duplicate_and_out_of_order_observation(self):
        self.origin()
        session = self.session(intent=None)
        self.bind(session)
        session["payment_intent"] = "pi_fixture"
        self.assertEqual(self.bind(session), self.bind(session))
        session["payment_intent"] = None
        self.assertEqual(self.bind(session)["intent_id"], "pi_fixture")
        session["payment_intent"] = "pi_other"
        with self.assertRaises(ValueError):
            self.bind(session)
        with self.assertRaises(ValueError):
            self.bind(self.session(session_id="cs_other"))

    def test_cross_order_session_and_intent_reuse(self):
        self.origin()
        self.bind(self.session())
        self.origin("order-b", "cs_other")
        with self.assertRaises(ValueError):
            self.bind(self.session("order-b", intent="pi_other"), "order-b")
        with self.assertRaises(ValueError):
            self.bind(self.session("order-b", session_id="cs_other"), "order-b")
        self.assertIsNone(self.reserve("order-b")["session_id"])
        self.assertIsNone(self.reserve("order-b")["intent_id"])

    def test_authenticated_context_and_amount(self):
        self.origin()
        session = self.session()
        with self.assertRaises(ValueError):
            self.bind(session, account="other")
        with self.assertRaises(ValueError):
            self.bind(session, live=True)
        session["amount_total"] = 2500
        with self.assertRaises(ValueError):
            self.bind(session)

    def test_lost_response_reconciliation_never_creates_new_attempt(self):
        first = self.reserve()
        # Simulated process restart before persisting a provider response.
        recovered = self.reserve()
        self.assertEqual(first, recovered)
        session = self.session()
        # Matching metadata alone must never recover an unknown outcome.
        with self.assertRaises(ValueError):
            self.bind(session)
        self.assertTrue(self.claim()["claimed"])
        with self.assertRaises(ValueError):
            self.bind(session)
        self.assertFalse(self.claim()["claimed"])
        self.assertEqual(first, self.reserve())
        self.origin()
        with self.assertRaises(ValueError):
            self.bind(self.session(session_id="cs_wrong"))
        self.assertEqual(first, self.reserve())
        result = self.bind(session)
        self.assertEqual(result["attempt_ref"], first["attempt_ref"])
        self.assertEqual(result["session_id"], "cs_fixture")
        self.assertFalse(result["fulfillment_authorized"])
        self.assertFalse(result["cash_verified"])

    def test_requires_preflight_and_reservation(self):
        session = self.session()
        with self.assertRaises(ValueError):
            self.reserve("missing")
        with self.assertRaises(ValueError):
            self.bind(session, "order-c")

    def test_provider_identity_scoped_to_account_and_environment(self):
        self.origin()
        self.bind(self.session())
        # Dispatch origin IDs are conservatively globally unique in this schema.
        # The same intent string may still occur in separate account/mode fixtures.
        self.origin("order-b", "cs_other_account", account="other")
        self.bind(self.session("order-b", session_id="cs_other_account", account="other"),
                  "order-b", account="other")
        self.origin("order-c", "cs_other_mode", live=True)
        self.bind(self.session("order-c", session_id="cs_other_mode", live=True),
                  "order-c", live=True)

    def test_legacy_bound_identity_without_origin_stays_on_hold(self):
        self.reserve()
        with closing(_open(self.db)) as con, con:
            con.execute("UPDATE pilot_checkout_binding SET session_id=?, intent_id=? WHERE order_ref=?",
                        ("cs_fixture", "pi_fixture", "order-a"))
        with self.assertRaises(ValueError):
            self.bind(self.session())
        with self.assertRaises(ValueError):
            self.claim()
        self.assertEqual(self.reserve()["session_id"], "cs_fixture")
        self.assertFalse(self.reserve()["fulfillment_authorized"])
