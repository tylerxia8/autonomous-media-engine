"""Offline write-ahead checkout dispatch claim. No transport or authority.

A claimed POST is never automatically replayed, even after a timeout. The
future authenticated adapter must reserve budget, check current gates, use
the exact stored request and key, disable SDK retries, and record the origin
ID from its own creation response. This module cannot attest that response.
Keep the database and request data private, outside the repository.
"""
from contextlib import closing
from urllib.parse import parse_qsl
import json
import re
import time

from .pilot_checkout_binding import _open as _binding_open, _descriptor, _read
from .pilot_preflight import _canonical, _digest, _ref


def _open(database):
    con = _binding_open(database)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS pilot_checkout_dispatch (
                order_ref TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                digest TEXT NOT NULL,
                session_origin TEXT,
                UNIQUE(session_origin)
            )""")
        con.commit()
    except BaseException:
        con.close()
        raise
    return con


def _read_claim(con, order_ref, current):
    row = con.execute(
        "SELECT payload,digest,session_origin FROM pilot_checkout_dispatch WHERE order_ref=?",
        (order_ref,)).fetchone()
    if row is None:
        raise ValueError("no durable dispatch claim")
    payload, digest, origin = row
    if digest != _digest(payload):
        raise ValueError("dispatch claim corrupted")
    record = json.loads(payload)
    if (record["binding_sha256"] != current["descriptor_sha256"]
            or record["attempt_ref"] != current["attempt_ref"]):
        raise ValueError("dispatch binding changed")
    return {"request": record, "request_sha256": digest,
            "session_origin": origin, "claimed": False,
            "live_enabled": False, "checkout_authorized": False,
            "fulfillment_authorized": False, "cash_verified": False}


def claim_request(database, order_ref, *, account_ref, live, api_version, body):
    """Persist exact form-encoded POST body before a possible first dispatch.

    Only the first successful claimant receives claimed=True. This is a
    local uniqueness result, not authorization. No retry is allowed here,
    even within Stripe's retention window; unknown outcomes stay held.
    """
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
    descriptor = _descriptor(database, order_ref, account_ref, live)
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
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
            if stored != stable:
                raise ValueError("exact checkout request changed")
            return result
        if current["session_id"] is not None or current["intent_id"] is not None:
            raise ValueError("preexisting provider binding requires manual reconciliation")
        payload = _canonical(dict(stable, first_claim_unix=int(time.time())))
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
