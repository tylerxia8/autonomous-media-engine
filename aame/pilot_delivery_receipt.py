"""Offline receipt and acceptance binding for the exact private delivery claim.

Only independently authenticated, complete external observations belong here.
The adapter must verify actual artifact bytes, recipient ACL (no public access),
operation identity, customer authority, and current reversal/rights state.
No transport, resend, payment reconciliation or finance writes are supplied.
Partial or uncertain delivery remains reconciliation-only under the original
claim. Synthetic and live storage must be isolated; no authority is returned.
"""
from contextlib import closing
import json
import time

from .pilot_approval_evidence import (
    _opaque, _assert_not_held, _read as _read_approval, _open as _approval_open,
)
from .pilot_preflight import _canonical, _digest
from .pilot_checkout_binding import _open
from .pilot_private_delivery import _read_delivery, _manifest


def _journal(database):
    con = _open(database)
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS pilot_delivery_receipts (
            order_ref TEXT PRIMARY KEY, operation_ref TEXT NOT NULL UNIQUE,
            evidence_ref TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
            digest TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS pilot_delivery_acceptance (
            order_ref TEXT PRIMARY KEY, evidence_ref TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL, digest TEXT NOT NULL)""")
        con.commit()
    except BaseException:
        con.close()
        raise
    return con


def _read(con, table, order_ref):
    # The table name is selected only by these internal call sites.
    columns = "evidence_ref,payload,digest"
    if table == "pilot_delivery_receipts":
        columns += ",operation_ref"
    elif table != "pilot_delivery_acceptance":
        raise ValueError("unknown delivery evidence journal")
    row = con.execute(
        f"SELECT {columns} FROM {table} WHERE order_ref=?",
        (order_ref,)).fetchone()
    if row is None:
        return None
    evidence, payload, digest = row[:3]
    record = json.loads(payload)
    if (_digest(payload) != digest or _canonical(record) != payload
            or record["order_ref"] != order_ref or record["evidence_ref"] != evidence
            or (table == "pilot_delivery_receipts" and record.get("operation_ref") != row[3])):
        raise ValueError("corrupt delivery evidence")
    return record, digest


def _result(record, digest):
    return dict(record=record, evidence_sha256=digest,
                authentication_verified=False, delivery_verified=False,
                earned_revenue=False, cash_verified=False, live_enabled=False,
                fulfillment_authorized=False)


def _timestamp(value, earliest):
    if type(value) is not int or not earliest <= value <= int(time.time()):
        raise ValueError("delivery evidence chronology mismatch")


def record_completion(database, order_ref, *, claim_sha256, operation_ref,
                      evidence_ref, acl_evidence_ref, destination_ref, artifacts,
                      observed_at, complete, recipient_only):
    """Journal an exact complete observation; never dispatch or retry.

    complete/recipient_only are assertions from the trusted adapter, not a
    verification of the remote provider. Reject partial/ambiguous observations.
    Record historical completion even after a hold, for reconciliation only.
    """
    for ref in (order_ref, operation_ref, evidence_ref, acl_evidence_ref, destination_ref):
        _opaque(ref)
    if complete is not True or recipient_only is not True:
        raise ValueError("complete recipient-only delivery evidence required")
    if len({operation_ref, evidence_ref, acl_evidence_ref}) != 3:
        raise ValueError("distinct operation, completion and ACL references required")
    with closing(_journal(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        claim = _read_delivery(con, order_ref)
        bound = claim["record"]
        if (claim_sha256 != claim["claim_sha256"] or destination_ref != bound["destination_ref"]
                or _manifest(artifacts, dict(count=len(bound["artifacts"]),
                    windows=[a["window"] for a in bound["artifacts"]])) != bound["artifacts"]):
            raise ValueError("completion does not match exact delivery claim")
        _timestamp(observed_at, bound["first_claim_unix"])
        record = dict(order_ref=order_ref, claim_sha256=claim_sha256,
                      plan_sha256=bound["plan_sha256"], live=bound["live"],
                      operation_ref=operation_ref, evidence_ref=evidence_ref,
                      acl_evidence_ref=acl_evidence_ref, destination_ref=destination_ref,
                      artifacts=bound["artifacts"], observed_at=observed_at)
        prior = _read(con, "pilot_delivery_receipts", order_ref)
        if prior:
            if prior[0] != record:
                raise ValueError("completion evidence changed; hold for reconciliation")
            return _result(*prior)
        if con.execute("""SELECT 1 FROM pilot_delivery_receipts
                          WHERE operation_ref=? OR evidence_ref=?""",
                       (operation_ref, evidence_ref)).fetchone():
            raise ValueError("delivery evidence already allocated")
        payload = _canonical(record)
        digest = _digest(payload)
        con.execute("INSERT INTO pilot_delivery_receipts VALUES (?,?,?,?,?)",
                    (order_ref, operation_ref, evidence_ref, payload, digest))
        return _result(record, digest)


def record_acceptance(database, order_ref, *, completion_sha256, claim_sha256,
                      evidence_ref, approver_ref, accepted_at):
    """Journal exact bundle acceptance, not an earned-cash allocation.

    A trusted intake must authenticate customer authority, explicit acceptance
    of this complete bundle, and independently check refunds/disputes. A
    held order cannot produce new acceptance evidence. No ledger calls here.
    """
    for ref in (order_ref, evidence_ref, approver_ref):
        _opaque(ref)
    with closing(_approval_open(database)):
        pass
    with closing(_journal(database)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        receipt = _read(con, "pilot_delivery_receipts", order_ref)
        if receipt is None:
            raise ValueError("complete delivery receipt required")
        delivery, digest = receipt
        claim = _read_delivery(con, order_ref)
        if (completion_sha256 != digest or claim_sha256 != claim["claim_sha256"]
                or claim_sha256 != delivery["claim_sha256"]):
            raise ValueError("acceptance does not match exact complete bundle")
        if evidence_ref in (delivery["evidence_ref"], delivery["operation_ref"],
                            delivery["acl_evidence_ref"]):
            raise ValueError("independent acceptance evidence required")
        _timestamp(accepted_at, delivery["observed_at"])
        record = dict(order_ref=order_ref, claim_sha256=claim_sha256,
                      completion_sha256=completion_sha256, live=delivery["live"],
                      evidence_ref=evidence_ref, approver_ref=approver_ref,
                      accepted_at=accepted_at)
        prior = _read(con, "pilot_delivery_acceptance", order_ref)
        if prior:
            if prior[0] != record:
                raise ValueError("acceptance evidence changed; hold for reconciliation")
            return _result(*prior)
        _assert_not_held(con, order_ref)
        # Explicit revocation is stored separately from the cancellation/expiry
        # hold table. Do not treat a historical delivery as a new acceptance.
        approval, approval_digest, revoked = _read_approval(con, order_ref)
        if revoked is not None:
            raise ValueError("approval revoked; new acceptance held")
        if (approval_digest != claim["record"]["approval_sha256"]
                or approval["plan_sha256"] != delivery["plan_sha256"]):
            raise ValueError("acceptance approval does not match delivery claim")
        if con.execute("SELECT 1 FROM pilot_delivery_acceptance WHERE evidence_ref=?",
                       (evidence_ref,)).fetchone():
            raise ValueError("acceptance evidence already allocated")
        payload = _canonical(record)
        digest = _digest(payload)
        con.execute("INSERT INTO pilot_delivery_acceptance VALUES (?,?,?,?)",
                    (order_ref, evidence_ref, payload, digest))
        return _result(record, digest)
