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


def record_approval(database, order_ref, *, plan_sha256, evidence_ref,
                    approver_ref, approved_at, expires_at):
    """Record already-collected evidence, not a signature verifier.

    First record is immutable; no replacement or renewal on the same order.
    Expired, revoked or changed evidence holds the order for reconciliation.
    """
    for ref in (order_ref, evidence_ref, approver_ref):
        _opaque(ref)
    now = int(time.time())
    if (type(approved_at) is not int or type(expires_at) is not int
            or not 0 < approved_at <= now < expires_at):
        raise ValueError("approval timestamps invalid or expired")
    with closing(_open(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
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
            if old != record or old_digest != digest or revoked is not None:
                raise ValueError("approval changed or revoked; hold")
        else:
            con.execute("INSERT INTO pilot_approval_evidence VALUES (?,?,?,?,NULL)",
                        (order_ref, evidence_ref, payload, digest))
        return _result(record, digest, None)


def read_current_approval(database, order_ref):
    """Inspect local evidence; external authority and revocation still required."""
    _opaque(order_ref)
    with closing(_open(database)) as con, con:
        con.execute("BEGIN")
        record, digest, revoked = _read(con, order_ref)
        now = int(time.time())
        if revoked is not None or not record["approved_at"] <= now < record["expires_at"]:
            raise ValueError("approval expired, revoked or not yet valid")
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
