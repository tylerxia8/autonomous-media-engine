"""Private offline approval evidence journal; never authenticates or authorizes.

Trusted intake must authenticate the actual customer and authority, verify
rights, exact plan approval and revocation independently. An opaque evidence
reference is not proof of signature or identity. No network or live gate.
"""
from contextlib import closing
import json
import re
import time

from .pilot_preflight import _open as _plan_open, _canonical, _digest, _ref


def _opaque(value):
    _ref(value)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("opaque private reference required")
    return value


def _open(database):
    con = _plan_open(database)
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS pilot_approval_evidence (
            order_ref TEXT PRIMARY KEY,
            evidence_ref TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL,
            digest TEXT NOT NULL,
            revoked_at INTEGER
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS pilot_approval_hold (
            order_ref TEXT PRIMARY KEY,
            reason TEXT NOT NULL,
            evidence_ref TEXT NOT NULL,
            held_at INTEGER NOT NULL
        )""")
        con.commit()
    except BaseException:
        con.close()
        raise
    return con


def _plan_digest(con, order_ref):
    row = con.execute(
        "SELECT payload,digest FROM pilot_preflight WHERE order_ref=?",
        (order_ref,)).fetchone()
    if row is None:
        raise ValueError("missing immutable plan")
    payload, digest = row
    plan = json.loads(payload)
    if (_digest(payload) != digest or _canonical(plan) != payload
            or plan.get("order_ref") != order_ref):
        raise ValueError("corrupt plan")
    return digest


def _read(con, order_ref):
    row = con.execute(
        "SELECT evidence_ref,payload,digest,revoked_at FROM pilot_approval_evidence WHERE order_ref=?",
        (order_ref,)).fetchone()
    if row is None:
        raise ValueError("no customer approval evidence")
    evidence_ref, payload, digest, revoked_at = row
    record = json.loads(payload)
    if (_digest(payload) != digest or _canonical(record) != payload
            or record["order_ref"] != order_ref
            or record["evidence_ref"] != evidence_ref
            or record["plan_sha256"] != _plan_digest(con, order_ref)):
        raise ValueError("approval evidence does not bind stored plan")
    return record, digest, revoked_at


def _result(record, digest, revoked_at):
    return dict(record=record, evidence_sha256=digest, revoked_at=revoked_at,
                authentication_verified=False, checkout_authorized=False,
                fulfillment_authorized=False, cash_verified=False,
                live_enabled=False)


def _assert_not_held(con, order_ref):
    if con.execute("SELECT 1 FROM pilot_approval_hold WHERE order_ref=?",
                   (order_ref,)).fetchone():
        raise ValueError("order has irreversible local approval hold")


def _hold(con, order_ref, reason, evidence_ref, now):
    con.execute("INSERT OR IGNORE INTO pilot_approval_hold VALUES (?,?,?,?)",
                (order_ref, reason, evidence_ref, now))


def _assert_current(con, record, now):
    if now >= record["expires_at"]:
        _hold(con, record["order_ref"], "expired", record["evidence_ref"], now)
        # Persist the observed expiry even though the caller receives a rejection.
        con.commit()
        raise ValueError("approval expired; irreversible local hold")
    if now < record["approved_at"]:
        raise ValueError("approval not yet valid")


def hold_order(database, order_ref, *, cancellation_ref):
    """Record an already-collected cancellation, even before plan/approval.

    The caller must authenticate cancellation and authority independently.
    An acknowledged local hold cannot be removed or used as live authority.
    """
    _opaque(order_ref)
    _opaque(cancellation_ref)
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        _hold(con, order_ref, "cancelled", cancellation_ref, int(time.time()))
        row = con.execute(
            "SELECT reason,evidence_ref,held_at FROM pilot_approval_hold WHERE order_ref=?",
            (order_ref,)).fetchone()
        return dict(order_ref=order_ref, reason=row[0], evidence_ref=row[1],
                    held_at=row[2], authentication_verified=False,
                    checkout_authorized=False, fulfillment_authorized=False,
                    cash_verified=False, live_enabled=False)


def record_approval(database, order_ref, *, plan_sha256, evidence_ref,
                    approver_ref, approved_at, expires_at):
    """Record already-collected evidence, not a signature verifier.

    First record is immutable; no replacement or renewal on the same order.
    Call only after independently authenticating the customer, authority and
    exact-plan approval; never route untrusted submissions here. A conflicting
    current, same-plan approval durably holds the order for reconciliation.
    Malformed, noncurrent or wrong-plan submissions are rejected, not adopted.
    Trusted intake must separately hold any authenticated cancellation or
    plan-change request. This journal cannot authenticate either.
    """
    for ref in (order_ref, evidence_ref, approver_ref):
        _opaque(ref)
    if (type(approved_at) is not int or type(expires_at) is not int
            or not 0 < approved_at < expires_at):
        raise ValueError("approval timestamps invalid")
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        _assert_not_held(con, order_ref)
        if plan_sha256 != _plan_digest(con, order_ref):
            raise ValueError("approval plan mismatch")
        record = dict(order_ref=order_ref, plan_sha256=plan_sha256,
                      evidence_ref=evidence_ref, approver_ref=approver_ref,
                      approved_at=approved_at, expires_at=expires_at)
        payload = _canonical(record)
        digest = _digest(payload)
        existing = con.execute(
            "SELECT 1 FROM pilot_approval_evidence WHERE order_ref=?",
            (order_ref,)).fetchone()
        if existing:
            old, old_digest, revoked = _read(con, order_ref)
            if revoked is not None:
                raise ValueError("approval revoked; hold")
            now = int(time.time())
            _assert_current(con, old, now)
            if old != record or old_digest != digest:
                if not approved_at <= now < expires_at:
                    raise ValueError("conflicting approval not current")
                _hold(con, order_ref, "conflicting_approval", evidence_ref, now)
                # Preserve the first immutable approval and persist the hold
                # before rejecting. No financial writes occur in this method.
                con.commit()
                raise ValueError("approval changed; irreversible local hold")
        else:
            now = int(time.time())
            if not approved_at <= now < expires_at:
                raise ValueError("approval timestamps invalid or expired")
            con.execute("INSERT INTO pilot_approval_evidence VALUES (?,?,?,?,NULL)",
                        (order_ref, evidence_ref, payload, digest))
        return _result(record, digest, None)


def read_current_approval(database, order_ref):
    """Inspect local evidence; external authority and revocation still required."""
    _opaque(order_ref)
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        _assert_not_held(con, order_ref)
        record, digest, revoked = _read(con, order_ref)
        if revoked is not None:
            raise ValueError("approval revoked")
        _assert_current(con, record, int(time.time()))
        return _result(record, digest, revoked)


def revoke_approval(database, order_ref, *, evidence_sha256):
    """Monotonic local hold; never clears a claim or authorizes a replacement."""
    _opaque(order_ref)
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        record, digest, revoked = _read(con, order_ref)
        if digest != evidence_sha256:
            raise ValueError("revocation evidence mismatch")
        if revoked is None:
            revoked = int(time.time())
            con.execute("UPDATE pilot_approval_evidence SET revoked_at=? WHERE order_ref=?",
                        (revoked, order_ref))
        return _result(record, digest, revoked)
