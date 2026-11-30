"""Offline one-shot private delivery claim; never a transport or authority.

A trusted caller must independently authenticate payment retrieval and customer
approval, verify current rights/STOP/private-route grant, verify each rendered
artifact against the immutable plan and exact destination ACL, bound all costs,
and recheck external conditions immediately before any external operation.
A successful claim is local uniqueness only; no dispatch or retry is supplied.
Private database only. Never store actual media, URLs or credentials here.
"""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import time

from .finance import FinanceLedger, FinanceError, _cents
from .pilot_preflight import _canonical, _digest
from .pilot_approval_evidence import (
    _opaque, _open as _approval_open, _read as _read_approval,
    _assert_not_held, _assert_current,
)
from .pilot_checkout_binding import _open, _descriptor, _read, _read_claim
from .checkout_evidence import ExpectedCheckout
from .capture_evidence import inspect_capture


def _manifest(artifacts, plan):
    if not isinstance(artifacts, (list, tuple)) or len(artifacts) != plan["count"]:
        raise ValueError("complete exact artifact bundle required")
    result = []
    for artifact, window in zip(artifacts, plan["windows"]):
        if not isinstance(artifact, dict) or set(artifact) != {"window", "sha256"}:
            raise ValueError("exact artifact manifest required")
        actual = artifact["window"]
        digest = artifact["sha256"]
        if (not isinstance(actual, (list, tuple)) or len(actual) != 2
                or any(type(v) is not int for v in actual) or list(actual) != window
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("artifact window or digest mismatch")
        result.append(dict(window=list(actual), sha256=digest))
    if len({a["sha256"] for a in result}) != len(result):
        raise ValueError("duplicate artifact digest")
    return result


def _read_delivery(con, order_ref):
    row = con.execute(
        "SELECT payload,digest,capture_ref,charge_id FROM pilot_private_delivery WHERE order_ref=?",
        (order_ref,)).fetchone()
    if row is None:
        raise ValueError("no private delivery claim")
    payload, digest, capture_ref, charge_id = row
    record = json.loads(payload)
    if (_digest(payload) != digest or _canonical(record) != payload
            or record["order_ref"] != order_ref
            or record.get("capture_ref") != capture_ref
            or record.get("charge_id") != charge_id):
        raise ValueError("corrupt private delivery claim")
    return dict(record=record, claim_sha256=digest, claimed=False,
                live_enabled=False, fulfillment_authorized=False,
                delivery_verified=False, cash_verified=False)


def claim_delivery(database, order_ref, *, account_ref, live, destination_ref,
                   artifacts, capture_ref, retrieved_at, session, intent, charge,
                   refunds, disputes, retrieved_account_ref, ledger, worst_case_cents):
    """Persist one complete exact-bundle claim under the shared budget lock.

    retrieved_at is the trusted transport's earliest retrieval timestamp of
    this capture snapshot (UTC Unix seconds); the 60-second local window is
    not proof of freshness or absence of a later refund. The caller must
    authenticate all five same-account responses and their exact query filters.
    This accepts only the customer-selected window route. An existing claim
    never returns claimed=True again, including after cancellation or timeout.
    No partial-bundle retry, delivery completion, or real cash entry is provided.
    """
    for value in (order_ref, destination_ref, capture_ref):
        _opaque(value)
    if not isinstance(ledger, FinanceLedger) or Path(ledger.path).resolve() != Path(database).resolve():
        raise FinanceError("delivery requires the same durable finance ledger")
    _cents(worst_case_cents)
    with closing(_approval_open(database)):
        pass
    descriptor = _descriptor(database, order_ref, account_ref, live)
    with closing(_open(database)) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS pilot_private_delivery (
            order_ref TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            digest TEXT NOT NULL,
            capture_ref TEXT NOT NULL UNIQUE,
            charge_id TEXT NOT NULL UNIQUE
        )""")
    with ledger._write() as con:
        current = _read(con, order_ref, descriptor)
        checkout = _read_claim(con, order_ref, current)
        payload, plan_digest = con.execute(
            "SELECT payload,digest FROM pilot_preflight WHERE order_ref=?",
            (order_ref,)).fetchone()
        plan = json.loads(payload)
        if (_digest(payload) != plan_digest or _canonical(plan) != payload
                or plan_digest != descriptor["plan_sha256"]
                or plan["order_ref"] != order_ref
                or plan.get("selection_mode") != "explicit_requested_windows"
                or plan.get("destination_ref") != destination_ref):
            raise ValueError("exact requested private plan required")
        key = "pilot-delivery:" + current["attempt_ref"]
        stable = dict(order_ref=order_ref, plan_sha256=plan_digest,
                      account_ref=account_ref, live=live, destination_ref=destination_ref,
                      artifacts=_manifest(artifacts, plan),
                      checkout_request_sha256=checkout["request_sha256"],
                      reservation_key=key, worst_case_cents=worst_case_cents)
        if con.execute("SELECT 1 FROM pilot_private_delivery WHERE order_ref=?",
                       (order_ref,)).fetchone():
            prior = _read_delivery(con, order_ref)
            if any(prior["record"].get(k) != v for k, v in stable.items()):
                raise ValueError("private delivery claim changed; hold")
            return prior
        _assert_not_held(con, order_ref)
        approval, approval_digest, revoked = _read_approval(con, order_ref)
        if (revoked is not None or approval["plan_sha256"] != plan_digest
                or checkout["request"].get("approval_sha256") != approval_digest):
            raise ValueError("checkout and delivery approval mismatch")
        now = int(time.time())
        _assert_current(con, approval, now)
        if (type(retrieved_at) is not int or not 0 <= now - retrieved_at <= 60
                or retrieved_at < checkout["request"]["first_claim_unix"]):
            raise ValueError("fresh capture snapshot required")
        if (not current["session_id"] or not current["intent_id"]
                or checkout["session_origin"] != current["session_id"]):
            raise ValueError("exact checkout origin and bound intent required")
        expected = ExpectedCheckout(order_ref, current["session_id"], account_ref,
                                    descriptor["amount_cents"], live)
        capture = inspect_capture(expected, session, intent, charge, refunds, disputes,
                                  retrieved_account_ref=retrieved_account_ref)
        metadata = session.get("metadata")
        if (not isinstance(metadata, dict)
                or metadata.get("aame_plan_sha256") != plan_digest
                or metadata.get("aame_attempt_ref") != current["attempt_ref"]
                or capture["payment_intent"] != current["intent_id"]):
            raise ValueError("capture identity does not match exact bound order")
        _opaque(capture["charge_id"])
        if con.execute("""SELECT 1 FROM pilot_private_delivery
                          WHERE capture_ref=? OR charge_id=?""",
                       (capture_ref, capture["charge_id"])).fetchone():
            raise ValueError("capture evidence already allocated")
        if not ledger._reserve_in_transaction(
                con, key, worst_case_cents, now=datetime.fromtimestamp(now, timezone.utc)):
            raise FinanceError("delivery reservation already exists; hold")
        record = dict(stable, approval_sha256=approval_digest,
                      capture_ref=capture_ref, retrieved_at=retrieved_at,
                      first_claim_unix=now, charge_id=capture["charge_id"],
                      capture_screen=capture["capture_screen"])
        payload = _canonical(record)
        con.execute("INSERT INTO pilot_private_delivery VALUES (?,?,?,?,?)",
                    (order_ref, payload, _digest(payload), capture_ref, capture["charge_id"]))
        return dict(_read_delivery(con, order_ref), claimed=True)
