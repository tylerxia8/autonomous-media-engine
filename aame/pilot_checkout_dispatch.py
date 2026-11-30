"""Offline write-ahead checkout dispatch claim. No transport or authority.

A claimed POST is never automatically replayed, even after a timeout. The
future authenticated adapter must reserve budget, check current gates, use
the exact stored request and key, disable SDK retries, and record the origin
ID from its own creation response. This module cannot attest that response.
Keep the database and request data private, outside the repository.
"""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl
import re
import time

from .finance import FinanceLedger, FinanceError, _cents
from .pilot_checkout_binding import _open, _descriptor, _read, _read_claim
from .pilot_preflight import _canonical, _digest, _ref
from .pilot_approval_evidence import (
    _open as _approval_open, _read as _read_approval,
    _assert_not_held, _assert_current,
)


def claim_request(database, order_ref, *, account_ref, live, api_version, body,
                  ledger, worst_case_cents):
    """Persist exact form-encoded POST body before a possible first dispatch.

    Only the first successful claimant receives claimed=True. This is a
    local uniqueness result, not authorization. A first claim requires current
    local exact-plan approval in the same write transaction. Existing claims
    remain reconciliation-only even after a cancellation. A fresh bounded
    cost hold shares the same ledger transaction. STOP, rights, authenticated
    authority and the external dispatch boundary remain ungated.
    No retry is allowed here,
    even within Stripe's retention window; unknown outcomes stay held.
    """
    if not isinstance(ledger, FinanceLedger) or Path(ledger.path).resolve() != Path(database).resolve():
        raise FinanceError("checkout requires the same durable finance ledger")
    _cents(worst_case_cents)
    if not isinstance(api_version, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}(?:\.[a-z]+)?", api_version):
        raise ValueError("explicit pinned API version required")
    if not isinstance(body, str) or not body.isascii() or not 0 < len(body) <= 16384:
        raise ValueError("bounded exact ASCII form body required")
    pairs = parse_qsl(body, keep_blank_values=True, strict_parsing=True,
                      max_num_fields=100, encoding="utf-8", errors="strict")
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate form field")
    # Initialize approval tables before taking the shared write lock. Never
    # call a schema initializer or open another connection inside that lock.
    with closing(_approval_open(database)):
        pass
    descriptor = _descriptor(database, order_ref, account_ref, live)
    with closing(_open(database)):
        pass
    with ledger._write() as con:
        current = _read(con, order_ref, descriptor)
        required = {
            "mode": "payment",
            "adaptive_pricing[enabled]": "false",
            "payment_method_types[0]": "card",
            "client_reference_id": order_ref,
            "metadata[aame_plan_sha256]": descriptor["plan_sha256"],
            "metadata[aame_attempt_ref]": current["attempt_ref"],
            "line_items[0][price_data][currency]": descriptor["currency"],
            "line_items[0][price_data][unit_amount]": str(descriptor["amount_cents"]),
            "line_items[0][quantity]": "1",
        }
        if any(fields.get(k) != v for k, v in required.items()):
            raise ValueError("request does not match durable descriptor")
        # Only the narrow one-line-item request is accepted. URLs and product
        # copy must be separately approved by the adapter; no customer PII.
        optional = {"success_url", "cancel_url",
                    "line_items[0][price_data][product_data][name]"}
        if set(fields) != set(required) | optional or any(not fields[k] for k in optional):
            raise ValueError("unexpected or incomplete checkout request fields")
        stable = {"method": "POST", "path": "/v1/checkout/sessions",
                  "api_version": api_version, "body": body,
                  "binding_sha256": current["descriptor_sha256"],
                  "attempt_ref": current["attempt_ref"],
                  "account_ref": account_ref, "live": live,
                  "idempotency_key": "aame-pilot-" + current["attempt_ref"]}
        existing = con.execute(
            "SELECT 1 FROM pilot_checkout_dispatch WHERE order_ref=?", (order_ref,)).fetchone()
        if existing:
            result = _read_claim(con, order_ref, current)
            stored = dict(result["request"])
            stored.pop("first_claim_unix")
            # Existing claims are reconciliation-only, including legacy rows.
            stored.pop("approval_sha256", None)
            prior_cost = stored.pop("worst_case_cents", None)
            prior_key = stored.pop("reservation_key", None)
            key = "pilot-checkout:" + current["attempt_ref"]
            if prior_cost is not None or prior_key is not None:
                if prior_cost != worst_case_cents or prior_key != key:
                    raise ValueError("exact checkout cost binding changed")
            elif worst_case_cents != 0:
                raise ValueError("legacy claim has no cost binding; hold")
            if stored != stable:
                raise ValueError("exact checkout request changed")
            return result
        if current["session_id"] is not None or current["intent_id"] is not None:
            raise ValueError("preexisting provider binding requires manual reconciliation")
        # The first claim and local approval/cancellation check share the
        # write transaction. _assert_current may commit an observed expiry;
        # no financial or dispatch writes may precede that check.
        _assert_not_held(con, order_ref)
        approval, approval_digest, revoked = _read_approval(con, order_ref)
        if revoked is not None or approval["plan_sha256"] != descriptor["plan_sha256"]:
            raise ValueError("approval revoked or plan mismatch")
        now = int(time.time())
        _assert_current(con, approval, now)
        key = "pilot-checkout:" + current["attempt_ref"]
        if not ledger._reserve_in_transaction(con, key, worst_case_cents,
                                               now=datetime.fromtimestamp(now, timezone.utc)):
            raise FinanceError("checkout reservation already exists; hold")
        payload = _canonical(dict(stable, first_claim_unix=now,
                                  approval_sha256=approval_digest,
                                  reservation_key=key, worst_case_cents=worst_case_cents))
        con.execute("INSERT INTO pilot_checkout_dispatch VALUES (?,?,?,NULL)",
                    (order_ref, payload, _digest(payload)))
        return dict(_read_claim(con, order_ref, current), claimed=True)


def record_origin(database, order_ref, *, account_ref, live, request_sha256, session_id):
    """Record the ID from the authenticated exact POST response, never metadata lookup.

    The trusted adapter must supply the matching request digest and response
    ID; this function does not establish provider authenticity. No recovery
    by guessed metadata or new POST is supported.
    """
    _ref(session_id)
    if not session_id.startswith("cs_"):
        raise ValueError("checkout session ID required")
    descriptor = _descriptor(database, order_ref, account_ref, live)
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        current = _read(con, order_ref, descriptor)
        result = _read_claim(con, order_ref, current)
        if (result["request_sha256"] != request_sha256
                or result["session_origin"] not in (None, session_id)
                or current["session_id"] not in (None, session_id)):
            raise ValueError("checkout origin mismatch")
        con.execute("UPDATE pilot_checkout_dispatch SET session_origin=? WHERE order_ref=?",
                    (session_id, order_ref))
        return _read_claim(con, order_ref, current)


def require_origin(database, order_ref, *, account_ref, live, session_id):
    """Before binding/classifying any fresh retrieved Session, require exact origin."""
    descriptor = _descriptor(database, order_ref, account_ref, live)
    with closing(_open(database)) as con, con:
        current = _read(con, order_ref, descriptor)
        result = _read_claim(con, order_ref, current)
        if (not result["session_origin"] or result["session_origin"] != session_id
                or current["session_id"] not in (None, session_id)):
            raise ValueError("unverified checkout origin; hold")
        return result
