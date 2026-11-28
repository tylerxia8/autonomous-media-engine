"""Offline cross-object capture screen for a narrow one-time USD pilot.

All inputs MUST be freshly retrieved in the same authenticated account and
environment. The caller must independently establish freshness, filter both
list requests by the exact PaymentIntent, and bind the expected checkout to
the persisted approved plan. No transport, side effects, or ledger authority.
"""
from collections.abc import Mapping

from .checkout_evidence import inspect_checkout


def _exact_cents(value, expected):
    return type(value) is int and value == expected


def _empty_list(response, url):
    # Do not mistake an omitted, paginated or malformed list for no reversals.
    return (isinstance(response, Mapping)
            and response.get("object") == "list"
            and response.get("url") == url
            and response.get("has_more") is False
            and isinstance(response.get("data"), list)
            and not response["data"])


def inspect_capture(expected, session, intent, charge, refunds, disputes, *,
                    retrieved_account_ref):
    """Reject any reversal history or ambiguous capture; never authorize work.

    refunds/disputes are responses from authenticated unbounded-by-date
    /v1/refunds and /v1/disputes queries filtered by this PaymentIntent.
    The API response does not attest the request's filters; the transport
    must enforce these bindings, not accept caller-supplied empty arrays.
    A successful snapshot is not a guarantee against a subsequent reversal.
    """
    result = inspect_checkout(expected, session,
                              retrieved_account_ref=retrieved_account_ref)
    if result["state"] not in ("provider_payment_reported", "test_payment_reported"):
        raise ValueError("checkout has not reported payment")
    if not isinstance(intent, Mapping) or not isinstance(charge, Mapping):
        raise ValueError("intent and charge evidence required")
    pi = result["payment_intent"]
    ch = intent.get("latest_charge")
    amount = expected.amount_cents
    if (intent.get("object") != "payment_intent"
            or intent.get("id") != pi
            or intent.get("livemode") is not expected.live
            or intent.get("currency") != "usd"
            or intent.get("status") != "succeeded"
            or not _exact_cents(intent.get("amount"), amount)
            or not _exact_cents(intent.get("amount_received"), amount)
            or not _exact_cents(intent.get("amount_capturable"), 0)
            or not isinstance(ch, str) or not ch.strip()):
        raise ValueError("intent capture mismatch")
    if (charge.get("object") != "charge"
            or charge.get("id") != ch
            or charge.get("payment_intent") != pi
            or charge.get("livemode") is not expected.live
            or charge.get("currency") != "usd"
            or charge.get("status") != "succeeded"
            or charge.get("paid") is not True
            or charge.get("captured") is not True
            or not _exact_cents(charge.get("amount"), amount)
            or not _exact_cents(charge.get("amount_captured"), amount)
            or not _exact_cents(charge.get("amount_refunded"), 0)
            or charge.get("refunded") is not False
            or charge.get("disputed") is not False
            or "review" not in charge or charge["review"] is not None):
        raise ValueError("charge capture or reversal mismatch")
    if not _empty_list(refunds, "/v1/refunds") or not _empty_list(
            disputes, "/v1/disputes"):
        raise ValueError("reversal history present or incomplete")
    return dict(result, charge_id=ch, capture_screen=(
        "live_snapshot_clear" if expected.live else "test_snapshot_clear"))
