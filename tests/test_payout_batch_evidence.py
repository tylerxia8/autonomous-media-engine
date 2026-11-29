import unittest

from aame.checkout_evidence import ExpectedCheckout
from aame.payout_batch_evidence import inspect_payout_batch


class PayoutBatchTests(unittest.TestCase):
    def setUp(self):
        self.expected = ExpectedCheckout("order", "cs_fixture", "merchant", 7500, False)
        self.session = dict(object="checkout.session", id="cs_fixture",
                            client_reference_id="order", livemode=False,
                            mode="payment", currency="usd", amount_total=7500,
                            status="complete", payment_status="paid",
                            payment_intent="pi_fixture")
        self.intent = dict(object="payment_intent", id="pi_fixture", livemode=False,
                           currency="usd", status="succeeded", amount=7500,
                           amount_received=7500, amount_capturable=0,
                           latest_charge="ch_fixture")
        self.charge = dict(object="charge", id="ch_fixture", payment_intent="pi_fixture",
                           livemode=False, currency="usd", status="succeeded",
                           paid=True, captured=True, amount=7500, amount_captured=7500,
                           amount_refunded=0, refunded=False, disputed=False,
                           review=None, balance_transaction="txn_pilot")
        self.refunds = dict(object="list", url="/v1/refunds", has_more=False, data=[])
        self.disputes = dict(object="list", url="/v1/disputes", has_more=False, data=[])
        self.payout = dict(object="payout", id="po_fixture", destination="ba_fixture",
                           livemode=False, currency="usd", type="bank_account",
                           automatic=True, method="standard", status="paid",
                           reconciliation_status="completed", amount=14500,
                           balance_transaction="txn_payout",
                           failure_balance_transaction=None, failure_code=None,
                           failure_message=None, original_payout=None, reversed_by=None)
        self.row = dict(object="balance_transaction", id="txn_pilot",
                        source="ch_fixture", type="charge", reporting_category="charge",
                        currency="usd", status="available", exchange_rate=None,
                        amount=7500, fee=250, net=7250)
        self.other = dict(self.row, id="txn_other", source="ch_other")
        self.page = dict(object="list", url="/v1/balance_transactions",
                         has_more=False, data=[self.row, self.other])

    def inspect(self, **overrides):
        args = dict(expected=self.expected, session=self.session, intent=self.intent,
                    charge=self.charge, refunds=self.refunds, disputes=self.disputes,
                    payout=self.payout, page=self.page, retrieved_account_ref="merchant",
                    expected_payout_id="po_fixture", approved_destination="ba_fixture")
        args.update(overrides)
        return inspect_payout_batch(**args)

    def test_mixed_batch_only_allocates_exact_pilot_candidate(self):
        result = self.inspect()
        self.assertEqual(result["batch_net_cents"], 14500)
        self.assertEqual(result["pilot_net_candidate_cents"], 7250)
        self.assertEqual(result["pilot_fee_cents"], 250)
        self.assertEqual(result["payout_screen"], "test_provider_candidate")
        for key in ("cash_verified", "bank_matched", "earned_revenue",
                    "fulfillment_authorized", "live_enabled"):
            self.assertIs(result[key], False)

    def test_payout_not_final_or_wrong_destination(self):
        for changes in (dict(status="failed"), dict(status="in_transit"),
                        dict(reconciliation_status="in_progress"),
                        dict(method="instant"), dict(automatic=False),
                        dict(destination="ba_other"), dict(reversed_by="po_other"),
                        dict(failure_code="failure"), dict(livemode=True),
                        dict(amount=True)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.inspect(payout=dict(self.payout, **changes))

    def test_partial_duplicate_or_wrong_batch(self):
        for changes in (dict(has_more=True), dict(has_more=0), dict(data=[]),
                        dict(data=[self.row]), dict(data=[self.row, self.row]),
                        dict(data=[self.other, dict(self.other, id="txn_third")]),
                        dict(data=[self.row, dict(self.other, id="txn_payout")])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.inspect(page=dict(self.page, **changes))

    def test_target_must_bind_and_use_exact_integer_arithmetic(self):
        for changes in (dict(source="ch_other"), dict(net=7249), dict(fee=250.0),
                        dict(status="pending"), dict(exchange_rate=1.0),
                        dict(currency="eur"), dict(type="topup")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.inspect(page=dict(self.page, data=[dict(self.row, **changes),
                                                       self.other]))
        with self.assertRaises(ValueError):
            self.inspect(page=dict(self.page, data=[self.row,
                                                    dict(self.other, source="ch_fixture")]))

    def test_reversal_and_account_mismatch(self):
        for changes in (dict(retrieved_account_ref="wrong"),
                        dict(charge=dict(self.charge, disputed=True)),
                        dict(refunds=dict(self.refunds, data=[{"status": "pending"}]))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.inspect(**changes)

    def test_signed_unrelated_adjustment_not_counted_as_pilot(self):
        adjustment = dict(self.other, id="txn_adjustment", source=None,
                          type="adjustment", reporting_category="other_adjustment",
                          amount=-100, fee=0, net=-100)
        result = self.inspect(payout=dict(self.payout, amount=14400),
                              page=dict(self.page, data=[self.row, self.other, adjustment]))
        self.assertEqual(result["pilot_net_candidate_cents"], 7250)
        self.assertEqual(result["batch_net_cents"], 14400)
        self.assertFalse(result["cash_verified"])
