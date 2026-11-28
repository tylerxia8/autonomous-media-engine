import unittest

from aame.checkout_evidence import ExpectedCheckout
from aame.capture_evidence import inspect_capture


class CaptureEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.expected = ExpectedCheckout("order", "session", "merchant", 7500, True)
        self.session = dict(object="checkout.session", id="session",
                            client_reference_id="order", livemode=True,
                            mode="payment", currency="usd", amount_total=7500,
                            status="complete", payment_status="paid",
                            payment_intent="intent")
        self.intent = dict(object="payment_intent", id="intent", livemode=True,
                           currency="usd", status="succeeded", amount=7500,
                           amount_received=7500, amount_capturable=0,
                           latest_charge="charge")
        self.charge = dict(object="charge", id="charge", payment_intent="intent",
                           livemode=True, currency="usd", status="succeeded",
                           paid=True, captured=True, amount=7500,
                           amount_captured=7500, amount_refunded=0,
                           refunded=False, disputed=False, review=None)
        self.refunds = dict(object="list", url="/v1/refunds", has_more=False, data=[])
        self.disputes = dict(object="list", url="/v1/disputes", has_more=False, data=[])

    def inspect(self, **overrides):
        inputs = dict(expected=self.expected, session=self.session, intent=self.intent,
                      charge=self.charge, refunds=self.refunds, disputes=self.disputes,
                      retrieved_account_ref="merchant")
        inputs.update(overrides)
        return inspect_capture(**inputs)

    def test_clear_snapshot_is_not_authority(self):
        result = self.inspect()
        self.assertEqual(result["capture_screen"], "live_snapshot_clear")
        self.assertEqual(result["charge_id"], "charge")
        for flag in ("cash_verified", "earned_revenue", "fulfillment_authorized",
                     "live_enabled"):
            self.assertIs(result[flag], False)

    def test_checkout_unpaid_or_wrong_account(self):
        for override in (dict(session=dict(self.session, payment_status="unpaid")),
                         dict(retrieved_account_ref="wrong")):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.inspect(**override)

    def test_intent_mismatches(self):
        for changes in (dict(id="wrong"), dict(status="requires_capture"),
                        dict(amount_received=7499), dict(amount=7500.0),
                        dict(amount_capturable=False), dict(latest_charge=None),
                        dict(livemode=False), dict(currency="eur")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.inspect(intent=dict(self.intent, **changes))

    def test_charge_mismatches(self):
        for changes in (dict(id="wrong"), dict(payment_intent="wrong"),
                        dict(captured=False), dict(paid=False),
                        dict(amount_captured=7499), dict(amount_refunded=1),
                        dict(amount_refunded=False), dict(refunded=True),
                        dict(disputed=True), dict(review="review"), dict(livemode=False)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.inspect(charge=dict(self.charge, **changes))

    def test_missing_review_fails_closed(self):
        charge = dict(self.charge)
        del charge["review"]
        with self.assertRaises(ValueError):
            self.inspect(charge=charge)

    def test_reversal_history_or_incomplete_lists(self):
        for key, original in (("refunds", self.refunds), ("disputes", self.disputes)):
            for value in (None, [], dict(original, has_more=True),
                          dict(original, has_more=0), dict(original, data=None),
                          dict(original, url="/wrong"), dict(original, data=[{"status":"pending"}]),
                          dict(original, data=[{"status":"won"}])):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.inspect(**{key: value})

    def test_test_environment_is_not_live(self):
        result = self.inspect(
            expected=ExpectedCheckout("order", "session", "merchant", 7500, False),
            session=dict(self.session, livemode=False),
            intent=dict(self.intent, livemode=False),
            charge=dict(self.charge, livemode=False))
        self.assertEqual(result["capture_screen"], "test_snapshot_clear")
        self.assertIs(result["live_enabled"], False)
