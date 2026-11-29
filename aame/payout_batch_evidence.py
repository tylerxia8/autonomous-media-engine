"""Provider-side payout candidate only; never verified bank cash.

Caller must freshly authenticate all retrievals in the same account and mode,
including the capture screen, exact payout and unfiltered-by-type/date list
with payout=<exact ID>. Response objects do not attest retrieval parameters.
Single complete page only; hold larger or ambiguous batches. No bank evidence,
ledger posting, payout request, or fulfillment authorization.
"""
from collections.abc import Mapping

from .capture_evidence import inspect_capture


def _id(value, prefix):
    return isinstance(value, str) and value.startswith(prefix) and len(value) > len(prefix)


def inspect_payout_batch(expected, session, intent, charge, refunds, disputes,
                         payout, page, *, retrieved_account_ref,
                         expected_payout_id, approved_destination):
    result = inspect_capture(expected, session, intent, charge, refunds, disputes,
                             retrieved_account_ref=retrieved_account_ref)
    if not _id(expected_payout_id, "po_") or not _id(approved_destination, "ba_"):
        raise ValueError("trusted payout and bank destination references required")
    if (not isinstance(payout, Mapping)
            or payout.get("object") != "payout"
            or payout.get("id") != expected_payout_id
            or payout.get("destination") != approved_destination
            or payout.get("livemode") is not expected.live
            or payout.get("currency") != "usd"
            or payout.get("type") != "bank_account"
            or payout.get("automatic") is not True
            or payout.get("method") != "standard"
            or payout.get("status") != "paid"
            or payout.get("reconciliation_status") != "completed"
            or type(payout.get("amount")) is not int
            or payout["amount"] <= 0
            or any(k not in payout or payout[k] is not None for k in (
                "failure_balance_transaction", "failure_code", "failure_message",
                "original_payout", "reversed_by"))):
        raise ValueError("payout not eligible for narrow reconciliation")
    target = charge.get("balance_transaction")
    if not _id(target, "txn_") or not _id(payout.get("balance_transaction"), "txn_"):
        raise ValueError("missing balance transaction references")
    if (not isinstance(page, Mapping) or page.get("object") != "list"
            or page.get("url") != "/v1/balance_transactions"
            or page.get("has_more") is not False
            or not isinstance(page.get("data"), list)
            or not 1 <= len(page["data"]) <= 100):
        raise ValueError("complete single-page payout list required")
    seen = set()
    total = 0
    match = None
    for row in page["data"]:
        if (not isinstance(row, Mapping)
                or row.get("object") != "balance_transaction"
                or not _id(row.get("id"), "txn_")
                or row["id"] in seen
                or row["id"] == payout["balance_transaction"]
                or row.get("currency") != "usd"
                or row.get("status") != "available"
                or any(type(row.get(k)) is not int for k in ("amount", "fee", "net"))
                or row["amount"] - row["fee"] != row["net"]):
            raise ValueError("ambiguous or malformed payout batch transaction")
        seen.add(row["id"])
        total += row["net"]
        if row["id"] == target:
            match = row
        elif row.get("source") == result["charge_id"]:
            raise ValueError("multiple balance rows for target charge; hold")
    if total != payout["amount"] or match is None:
        raise ValueError("batch total or target mismatch")
    if (match.get("source") != result["charge_id"]
            or match.get("type") != "charge"
            or match.get("reporting_category") != "charge"
            or "exchange_rate" not in match or match["exchange_rate"] is not None
            or match["amount"] != expected.amount_cents
            or not 0 <= match["fee"] < match["amount"]):
        raise ValueError("pilot balance transaction mismatch")
    return dict(result, payout_id=expected_payout_id,
                balance_transaction_id=target, batch_net_cents=total,
                pilot_gross_cents=match["amount"], pilot_fee_cents=match["fee"],
                pilot_net_candidate_cents=match["net"],
                payout_screen="live_provider_candidate" if expected.live
                else "test_provider_candidate", bank_matched=False)
