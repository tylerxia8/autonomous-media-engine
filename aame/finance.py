"""Transactional USD budget reservations and cash reconciliation."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import sqlite3


INITIAL_CEILING = 5_000
FIRST_WEEK_CEILING = 3_000
MONTHLY_CEILING = 30_000
ZERO = timedelta(0)


class FinanceError(ValueError):
    """A budget rule or immutable ledger identity rejected the operation."""


def _utc(value: datetime) -> str:
    if value.utcoffset() != ZERO:
        raise FinanceError("ledger timestamps must be UTC")
    return value.isoformat(timespec="microseconds")


def _cents(value: int, *, minimum: int = 0, maximum: int = 10**12) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise FinanceError("invalid USD cent amount")


def _reference(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise FinanceError("nonempty event key and evidence reference required")


class FinanceLedger:
    """File-backed ledger. Callers verify owner and settlement evidence first."""

    def __init__(self, path, *, launch_at: datetime):
        self.path = path
        self.launch = _utc(launch_at)
        self.week_end = _utc(launch_at + timedelta(days=7))
        if str(path) in ("", ":memory:"):
            raise FinanceError("a persistent SQLite path is required")
        with closing(self._connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS budget (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    launch TEXT NOT NULL,
                    initial_cents INTEGER NOT NULL DEFAULT 0,
                    first_week_cents INTEGER NOT NULL DEFAULT 0,
                    monthly_cents INTEGER NOT NULL DEFAULT 0,
                    peak_risk_cents INTEGER NOT NULL DEFAULT 0,
                    frozen INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS budget_approvals (
                    reference TEXT PRIMARY KEY NOT NULL,
                    recorded_at TEXT NOT NULL,
                    initial_cents INTEGER NOT NULL,
                    first_week_cents INTEGER NOT NULL,
                    monthly_cents INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS budget_decision_revisions (
                    revision INTEGER PRIMARY KEY CHECK (revision > 0),
                    approval_ref TEXT UNIQUE NOT NULL REFERENCES budget_approvals(reference)
                );
                CREATE TABLE IF NOT EXISTS rejected_budget_revisions (
                    revision INTEGER PRIMARY KEY CHECK (revision > 0),
                    approval_ref TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    initial_cents INTEGER NOT NULL,
                    first_week_cents INTEGER NOT NULL,
                    monthly_cents INTEGER NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rejected_budget_references (
                    approval_ref TEXT PRIMARY KEY NOT NULL,
                    first_observed_revision INTEGER NOT NULL CHECK (first_observed_revision > 0)
                );
                CREATE TABLE IF NOT EXISTS reservations (
                    key TEXT PRIMARY KEY NOT NULL,
                    reserved_at TEXT NOT NULL,
                    reserved_cents INTEGER NOT NULL,
                    expense_cents INTEGER,
                    resolved_at TEXT,
                    resolution_evidence TEXT,
                    resolved_as_paid INTEGER,
                    paid_at TEXT,
                    payment_evidence TEXT
                );
                CREATE TABLE IF NOT EXISTS expense_overruns (
                    reservation_key TEXT PRIMARY KEY NOT NULL REFERENCES reservations(key),
                    actual_cents INTEGER NOT NULL,
                    observed_at TEXT NOT NULL,
                    evidence TEXT UNIQUE NOT NULL
                );
                CREATE TABLE IF NOT EXISTS late_expense_links (
                    reservation_key TEXT PRIMARY KEY NOT NULL REFERENCES expense_overruns(reservation_key),
                    original_key TEXT NOT NULL REFERENCES reservations(key),
                    CHECK (reservation_key != original_key)
                );
                CREATE TABLE IF NOT EXISTS financial_events (
                    key TEXT PRIMARY KEY NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('estimate', 'approval', 'cash', 'reversal')),
                    cents INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    reverses TEXT REFERENCES financial_events(key)
                );
                CREATE TABLE IF NOT EXISTS earned_allocations (
                    receipt_key TEXT PRIMARY KEY NOT NULL REFERENCES financial_events(key),
                    order_ref TEXT UNIQUE NOT NULL,
                    acceptance_evidence TEXT UNIQUE NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS unique_settlement_evidence
                ON financial_events(kind, evidence) WHERE kind IN ('cash', 'reversal');
            """)
        with self._write() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget (singleton, launch) VALUES (1, ?)",
                (self.launch,),
            )
            if self._policy(connection)["launch"] != self.launch:
                raise FinanceError("launch date conflicts with the existing ledger")

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _write(self):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _time(self, now):
        timestamp = _utc(now)
        if timestamp < self.launch:
            raise FinanceError("ledger activity predates launch")
        return timestamp

    @staticmethod
    def _policy(connection):
        return connection.execute("SELECT * FROM budget WHERE singleton = 1").fetchone()

    @staticmethod
    def _legacy_allocation_conflicts(connection):
        """Audit existing rows without guessing which historical entry is correct."""
        return connection.execute("""
            WITH allocations AS (
                SELECT key AS reservation_key, resolution_evidence AS evidence
                FROM reservations WHERE resolution_evidence IS NOT NULL
                UNION
                SELECT key, payment_evidence FROM reservations WHERE payment_evidence IS NOT NULL
                UNION
                SELECT reservation_key, evidence FROM expense_overruns
            ), cross_reservation AS (
                SELECT evidence FROM allocations GROUP BY evidence HAVING COUNT(*) > 1
            )
            SELECT (SELECT COUNT(*) FROM cross_reservation) +
                (SELECT COUNT(*) FROM reservations WHERE resolved_as_paid = 0
                    AND payment_evidence = resolution_evidence)
        """).fetchone()[0]

    @staticmethod
    def _pilot_ledger(connection):
        # Until authenticated, exact-order bank allocation exists, the pilot
        # journal must live in a dedicated ledger. Block generic allocation
        # for the entire database, not just known order IDs (aliases bypass
        # an order-only check). Even an empty initialized journal is a hold.
        return connection.execute("""
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'pilot_preflight'
        """).fetchone() is not None

    @staticmethod
    def _totals(connection):
        events = {
            row["kind"]: row["amount"]
            for row in connection.execute("""
                SELECT kind, SUM(cents) AS amount FROM financial_events GROUP BY kind
            """)
        }
        costs = connection.execute("""
            SELECT
                COALESCE(SUM(expense_cents), 0) AS incurred,
                COALESCE(SUM(CASE WHEN paid_at IS NOT NULL THEN expense_cents END), 0) AS paid,
                COALESCE(SUM(CASE WHEN expense_cents IS NULL THEN reserved_cents END), 0) AS reserved
            FROM reservations
        """).fetchone()
        overruns = connection.execute("""
            SELECT COUNT(*) AS incidents, COALESCE(SUM(o.actual_cents - r.reserved_cents), 0) AS excess
            FROM expense_overruns o JOIN reservations r ON r.key = o.reservation_key
        """).fetchone()
        conflicts = FinanceLedger._legacy_allocation_conflicts(connection)
        cash = events.get("cash", 0) - events.get("reversal", 0)
        # Only an independently accepted, whole-receipt order allocation can
        # contribute to expansion. Legacy receipts remain unclassified.
        earned = connection.execute("""
            SELECT COALESCE(SUM(f.cents - COALESCE((
                SELECT SUM(r.cents) FROM financial_events r
                WHERE r.kind = 'reversal' AND r.reverses = f.key
            ), 0)), 0)
            FROM earned_allocations a JOIN financial_events f ON f.key = a.receipt_key
            WHERE f.kind = 'cash'
        """).fetchone()[0]
        pilot_hold = FinanceLedger._pilot_ledger(connection)
        if pilot_hold:
            # Keep historical raw cash and allocation rows for reconciliation,
            # but do not rely on unbound classifications for budget expansion.
            earned = 0
        paid = costs["paid"]
        unpaid = costs["incurred"] - paid
        outstanding = costs["reserved"] + unpaid
        return {
            "estimated_cents": events.get("estimate", 0),
            "approved_cents": events.get("approval", 0),
            "received_cash_cents": cash,
            "earned_cleared_cash_cents": earned,
            "pilot_earned_allocation_held": pilot_hold,
            "unclassified_cleared_cash_cents": cash - earned,
            "gross_received_cash_cents": events.get("cash", 0),
            "reversed_cash_cents": events.get("reversal", 0),
            "expenses_cents": costs["incurred"],
            "cash_paid_cents": paid,
            "reserved_cents": costs["reserved"],
            "unpaid_expense_cents": unpaid,
            "outstanding_cents": outstanding,
            "net_cash_cents": cash - paid,
            "capital_at_risk_cents": max(0, paid + outstanding - cash),
            "unreviewed_overrun_count": overruns["incidents"],
            "overrun_excess_cents": overruns["excess"],
            "legacy_expense_allocation_conflict_count": conflicts,
            "verified_cash_break_even": (
                not conflicts and not overruns["incidents"]
                and earned > 0 and earned >= costs["incurred"] + costs["reserved"]
            ),
        }

    @staticmethod
    def _week_exposure(connection, week_end):
        # A late incremental liability belongs to its original commitment
        # cohort, without changing its actual observation or payment time.
        return connection.execute("""
            SELECT COALESCE(SUM(COALESCE(r.expense_cents, r.reserved_cents)), 0)
            FROM reservations r
            LEFT JOIN late_expense_links l ON l.reservation_key = r.key
            LEFT JOIN reservations parent ON parent.key = l.original_key
            WHERE COALESCE(parent.reserved_at, r.reserved_at) < ?
        """, (week_end,)).fetchone()[0]

    @staticmethod
    def _week_observed_exposure(connection, week_end):
        return connection.execute("""
            SELECT COALESCE(SUM(COALESCE(expense_cents, reserved_cents)), 0)
            FROM reservations WHERE reserved_at < ?
        """, (week_end,)).fetchone()[0]

    @staticmethod
    def _monthly_commitment_cohorts(connection):
        # Diagnostic allocation by original commitment month, not the
        # monthly budget gate (which also includes carryover and payments).
        return dict(connection.execute("""
            SELECT substr(COALESCE(parent.reserved_at, r.reserved_at), 1, 7),
                   SUM(COALESCE(r.expense_cents, r.reserved_cents))
            FROM reservations r
            LEFT JOIN late_expense_links l ON l.reservation_key = r.key
            LEFT JOIN reservations parent ON parent.key = l.original_key
            GROUP BY 1 ORDER BY 1
        """).fetchall())

    @staticmethod
    def _month_exposure(connection, month):
        # Charge open or unpaid exposure and allocations made, incurred, or
        # paid this month. A row contributes at most once in any given month.
        return connection.execute("""
            SELECT COALESCE(SUM(COALESCE(expense_cents, reserved_cents)), 0)
            FROM reservations WHERE substr(reserved_at, 1, 7) = ?
                OR substr(resolved_at, 1, 7) = ? OR substr(paid_at, 1, 7) = ?
                OR paid_at IS NULL
        """, (month, month, month)).fetchone()[0]

    def _update_risk(self, connection):
        totals = self._totals(connection)
        connection.execute("""
            UPDATE budget SET peak_risk_cents = MAX(peak_risk_cents, ?)
            WHERE singleton = 1
        """, (totals["capital_at_risk_cents"],))
        return totals

    def authorize_limits(
        self, *, initial_cents, first_week_cents, monthly_cents, approval_ref, now,
        decision_revision=None,
    ):
        """Record a verified owner's limit decision.

        A live intake must authenticate the current owner decision and its
        monotonic revision independently of the observation timestamp. On
        migration, the first revision must be the verified current decision,
        not a historical replay. Each approval_ref identifies one immutable
        authenticated decision; recovery from a rejected current or newer
        revision requires a fresh reference. Unversioned callers are legacy offline only;
        once a revision is recorded no new unversioned decision is accepted.
        """
        timestamp = self._time(now)
        _reference(approval_ref)
        amounts = (initial_cents, first_week_cents, monthly_cents)
        # Reject malformed amounts before touching authority. A well-formed
        # authenticated revision outside the policy is different: observe it
        # durably without applying any of its requested caps.
        for amount in amounts:
            _cents(amount)
        if decision_revision is not None:
            _cents(decision_revision, minimum=1)
        outside_policy = any(amount > ceiling for amount, ceiling in zip(
            amounts, (INITIAL_CEILING, FIRST_WEEK_CEILING, MONTHLY_CEILING),
        ))
        if outside_policy and decision_revision is None:
            raise FinanceError("invalid USD cent amount")
        rejection = None
        with self._write() as connection:
            latest = connection.execute("""
                SELECT MAX(revision) FROM (
                    SELECT revision FROM budget_decision_revisions
                    UNION ALL SELECT revision FROM rejected_budget_revisions
                )
            """).fetchone()[0]
            previous = connection.execute("""
                SELECT a.initial_cents, a.first_week_cents, a.monthly_cents, r.revision
                FROM budget_approvals a
                LEFT JOIN budget_decision_revisions r ON r.approval_ref = a.reference
                WHERE a.reference = ?
            """, (approval_ref,)).fetchone()
            if previous is not None and tuple(previous) == (*amounts, decision_revision):
                # Historical exact replays cannot restore authority.
                return
            if latest is not None:
                if decision_revision is None:
                    raise FinanceError("ordered owner decision revision required")
                if decision_revision < latest:
                    raise FinanceError("stale owner decision revision")
                if decision_revision == latest:
                    rejection = "conflicting current owner decision revision; paid work frozen"
            elif decision_revision is None:
                last_observed = connection.execute(
                    "SELECT MAX(recorded_at) FROM budget_approvals"
                ).fetchone()[0]
                if previous is not None:
                    raise FinanceError("owner approval reference already used")
                if last_observed is not None and timestamp < last_observed:
                    raise FinanceError("backdated legacy owner approval")
            rejected_reference = connection.execute("""
                SELECT 1 FROM rejected_budget_revisions WHERE approval_ref = ?
                UNION ALL
                SELECT 1 FROM rejected_budget_references WHERE approval_ref = ?
                LIMIT 1
            """, (approval_ref, approval_ref)).fetchone()
            if rejection is None and (previous is not None or rejected_reference is not None):
                rejection = "owner approval reference already used"
            if rejection is None and outside_policy:
                rejection = "authenticated owner decision exceeds hard ceiling; paid work frozen"
            if rejection is None:
                totals = self._totals(connection)
                if totals["legacy_expense_allocation_conflict_count"]:
                    rejection = "historical expense allocation conflict requires reconciliation"
                elif totals["unreviewed_overrun_count"]:
                    rejection = "expense overrun requires incident reconciliation; budget remains frozen"
                elif monthly_cents > INITIAL_CEILING and (
                    not totals["verified_cash_break_even"]
                    or totals["capital_at_risk_cents"] != 0
                ):
                    rejection = "expanded monthly ceiling requires cleared cash break-even and coverage"
            if rejection is not None:
                if decision_revision is None:
                    raise FinanceError(rejection)
                # Only a trusted intake may call with authenticated revisions.
                # Preserve the highest observed revision even when its caps
                # cannot be enacted. Neither a same-revision retry nor an
                # older accepted replay can clear this hold.
                # Keep references of same-revision conflicts too; the
                # high-water journal has only one row per revision.
                connection.execute("""
                    INSERT OR IGNORE INTO rejected_budget_references VALUES (?, ?)
                """, (approval_ref, decision_revision))
                if latest is None or decision_revision > latest:
                    connection.execute("""
                        INSERT INTO rejected_budget_revisions VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (decision_revision, approval_ref, timestamp, *amounts, rejection))
                connection.execute("UPDATE budget SET frozen = 1 WHERE singleton = 1")
            else:
                connection.execute("""
                    INSERT INTO budget_approvals VALUES (?, ?, ?, ?, ?)
                """, (approval_ref, timestamp, *amounts))
                if decision_revision is not None:
                    connection.execute("""
                        INSERT INTO budget_decision_revisions VALUES (?, ?)
                    """, (decision_revision, approval_ref))
                connection.execute("""
                    UPDATE budget SET initial_cents = ?, first_week_cents = ?,
                        monthly_cents = ?, frozen = 0 WHERE singleton = 1
                """, amounts)
        if rejection is not None:
            raise FinanceError(rejection)

    def reserve(self, key, cents, *, now):
        """Commit the bounded worst-case cost atomically. Holds do not expire."""
        timestamp = self._time(now)
        _reference(key)
        _cents(cents)
        with self._write() as connection:
            self._reserve_in_transaction(connection, key, cents, now=now)

    def _reserve_in_transaction(self, connection, key, cents, *, now):
        """Internal shared-write-lock primitive; True only for a fresh hold.

        Caller must use this ledger's connection with BEGIN IMMEDIATE and
        own the commit/rollback. Never commit or open another writer here.
        """
        if not connection.in_transaction:
            raise FinanceError("reservation requires an active write transaction")
        timestamp = self._time(now)
        _reference(key)
        _cents(cents)
        if self._policy(connection)["launch"] != self.launch:
            raise FinanceError("launch date conflicts with the existing ledger")
        previous = connection.execute(
            "SELECT reserved_cents FROM reservations WHERE key = ?", (key,),
        ).fetchone()
        if previous is not None:
            if previous["reserved_cents"] != cents:
                raise FinanceError("reservation key already used for a different amount")
            return False

        policy = self._policy(connection)
        totals = self._totals(connection)
        if cents:
            if totals["legacy_expense_allocation_conflict_count"]:
                raise FinanceError("historical expense allocation conflict requires reconciliation")
            if policy["frozen"]:
                raise FinanceError("paid work frozen pending owner approval")
            # Owner authorization is a cumulative gross spending cap, not
            # a replenishable net-risk allowance. Receipts never restore it.
            if policy["monthly_cents"] <= INITIAL_CEILING:
                exposure = totals["expenses_cents"] + totals["reserved_cents"]
                if exposure + cents > policy["initial_cents"]:
                    raise FinanceError("initial risk limit exceeded (cumulative spending cap)")
            elif (
                not totals["verified_cash_break_even"]
                or totals["earned_cleared_cash_cents"]
                < totals["expenses_cents"] + totals["reserved_cents"] + cents
            ):
                raise FinanceError("expanded spending requires earned cash break-even and coverage")
            if timestamp < self.week_end:
                week = self._week_exposure(connection, self.week_end)
                if week + cents > policy["first_week_cents"]:
                    raise FinanceError("first-week limit exceeded")
            month = self._month_exposure(connection, timestamp[:7])
            if month + cents > policy["monthly_cents"]:
                raise FinanceError("monthly limit exceeded")

        connection.execute("""
            INSERT INTO reservations (key, reserved_at, reserved_cents) VALUES (?, ?, ?)
        """, (key, timestamp, cents))
        self._update_risk(connection)
        return True

    def resolve(self, key, *, expense_cents, now, evidence, paid=True):
        """Replace a hold with confirmed expense and release only the unused portion."""
        timestamp = self._time(now)
        _cents(expense_cents)
        _reference(evidence)
        if type(paid) is not bool:
            raise FinanceError("paid must be a boolean")
        with self._write() as connection:
            previous = self._reservation(connection, key, timestamp)
            if previous["expense_cents"] is not None:
                if (
                    previous["expense_cents"] != expense_cents
                    or previous["resolution_evidence"] != evidence
                    or previous["resolved_as_paid"] != paid
                ):
                    raise FinanceError("reservation already resolved with different evidence")
                return
            if connection.execute(
                "SELECT 1 FROM expense_overruns WHERE evidence = ?", (evidence,)
            ).fetchone():
                raise FinanceError("overrun evidence already allocated")
            self._check_expense_allocation(connection, key, evidence)
            if expense_cents > previous["reserved_cents"]:
                raise FinanceError("confirmed expense exceeds the reservation")
            before = self._totals(connection)
            connection.execute("""
                UPDATE reservations SET expense_cents = ?, resolved_at = ?,
                    resolution_evidence = ?, resolved_as_paid = ?, paid_at = ?,
                    payment_evidence = ? WHERE key = ?
            """, (
                expense_cents, timestamp, evidence, paid, timestamp if paid else None,
                evidence if paid else None, key,
            ))
            self._handle_break_even_loss(connection, before)

    def record_expense_overrun(self, key, *, actual_cents, now, evidence):
        """Journal a confirmed liability above a hold; never authorize an overrun.

        Offline primitive for a trusted reconciliation caller only. Evidence
        must be an independently authenticated, unique expense allocation,
        not a raw webhook or a shared invoice ID. The original reserved
        amount remains immutable; accrued expense replaces its exposure so
        the liability is counted once, never as a cleared payment. No
        incident-clearance or live integration is provided.
        """
        timestamp = self._time(now)
        _cents(actual_cents, minimum=1)
        _reference(evidence)
        with self._write() as connection:
            previous = self._reservation(connection, key, timestamp)
            incident = connection.execute(
                "SELECT * FROM expense_overruns WHERE reservation_key = ?", (key,)
            ).fetchone()
            if incident is not None:
                if incident["actual_cents"] != actual_cents or incident["evidence"] != evidence:
                    raise FinanceError("overrun incident already recorded with different evidence")
                return
            if previous["expense_cents"] is not None:
                raise FinanceError("already resolved reservation requires separate incident review")
            if actual_cents <= previous["reserved_cents"]:
                raise FinanceError("expense does not exceed the reservation")
            if connection.execute(
                "SELECT 1 FROM reservations WHERE resolution_evidence = ? OR payment_evidence = ?",
                (evidence, evidence),
            ).fetchone():
                raise FinanceError("overrun evidence already allocated")
            connection.execute("""
                INSERT INTO expense_overruns VALUES (?, ?, ?, ?)
            """, (key, actual_cents, timestamp, evidence))
            connection.execute("""
                UPDATE reservations SET expense_cents = ?, resolved_at = ?,
                    resolution_evidence = ?, resolved_as_paid = 0 WHERE key = ?
            """, (actual_cents, timestamp, evidence, key))
            connection.execute("UPDATE budget SET frozen = 1 WHERE singleton = 1")
            self._update_risk(connection)

    def record_late_expense(self, original_key, key, *, incremental_cents, now, evidence):
        """Record a confirmed incremental liability after an original hold resolved.

        Reconciliation only, never a dispatch or cost authorization. A trusted
        caller authenticates the incremental expense, its original commitment,
        and unique allocation reference independently. The zero-hold child is
        created already accrued and frozen in one transaction, even above cap.
        Its original paid/accrued row remains immutable. No automatic clearance.
        """
        timestamp = self._time(now)
        for ref in (original_key, key, evidence):
            _reference(ref)
        _cents(incremental_cents, minimum=1)
        if original_key == key:
            raise FinanceError("late expense requires a distinct child key")
        with self._write() as connection:
            original = self._reservation(connection, original_key, timestamp)
            if original["resolved_at"] is None or timestamp < original["resolved_at"]:
                raise FinanceError("late expense requires a resolved original")
            if connection.execute(
                "SELECT 1 FROM late_expense_links WHERE reservation_key = ?",
                (original_key,),
            ).fetchone():
                raise FinanceError("late expense must reference the original commitment")
            previous = connection.execute("""
                SELECT l.original_key, o.actual_cents, o.evidence
                FROM late_expense_links l JOIN expense_overruns o
                    ON o.reservation_key = l.reservation_key
                WHERE l.reservation_key = ?
            """, (key,)).fetchone()
            if previous is not None:
                if tuple(previous) != (original_key, incremental_cents, evidence):
                    raise FinanceError("late expense already recorded with different evidence")
                return
            if connection.execute("SELECT 1 FROM reservations WHERE key = ?", (key,)).fetchone():
                raise FinanceError("late expense child key already allocated")
            if connection.execute(
                "SELECT 1 FROM expense_overruns WHERE evidence = ?", (evidence,)
            ).fetchone():
                raise FinanceError("overrun evidence already allocated")
            self._check_expense_allocation(connection, key, evidence)
            connection.execute("""
                INSERT INTO reservations
                    (key, reserved_at, reserved_cents, expense_cents, resolved_at,
                     resolution_evidence, resolved_as_paid)
                VALUES (?, ?, 0, ?, ?, ?, 0)
            """, (key, timestamp, incremental_cents, timestamp, evidence))
            connection.execute("""
                INSERT INTO expense_overruns VALUES (?, ?, ?, ?)
            """, (key, incremental_cents, timestamp, evidence))
            connection.execute("""
                INSERT INTO late_expense_links VALUES (?, ?)
            """, (key, original_key))
            connection.execute("UPDATE budget SET frozen = 1 WHERE singleton = 1")
            self._update_risk(connection)

    def pay_expense(self, key, *, now, evidence):
        """Match previously accrued expense against cleared cash payment evidence."""
        timestamp = self._time(now)
        _reference(evidence)
        with self._write() as connection:
            previous = self._reservation(connection, key, timestamp)
            if previous["resolved_at"] is None or timestamp < previous["resolved_at"]:
                raise FinanceError("payment requires a previously confirmed expense")
            if previous["paid_at"] is not None:
                if previous["payment_evidence"] != evidence:
                    raise FinanceError("expense is already paid with different evidence")
                return
            if connection.execute(
                "SELECT 1 FROM expense_overruns WHERE evidence = ?", (evidence,)
            ).fetchone():
                raise FinanceError("overrun evidence is not cleared payment evidence")
            if evidence == previous["resolution_evidence"]:
                raise FinanceError("accrual evidence is not cleared payment evidence")
            self._check_expense_allocation(connection, key, evidence)
            before = self._totals(connection)
            connection.execute("""
                UPDATE reservations SET paid_at = ?, payment_evidence = ? WHERE key = ?
            """, (timestamp, evidence, key))
            self._handle_break_even_loss(connection, before)

    @staticmethod
    def _check_expense_allocation(connection, key, evidence):
        """Reject reuse across reservations under the existing write lock.

        Trusted callers must supply unique authenticated allocation references,
        not shared invoice or bank-batch IDs. A directly paid resolution may
        use one reference for both columns on the same reservation.
        """
        if connection.execute("""
            SELECT 1 FROM reservations WHERE key != ?
                AND (resolution_evidence = ? OR payment_evidence = ?)
        """, (key, evidence, evidence)).fetchone():
            raise FinanceError("expense allocation evidence already allocated")

    @staticmethod
    def _reservation(connection, key, timestamp):
        previous = connection.execute(
            "SELECT * FROM reservations WHERE key = ?", (key,),
        ).fetchone()
        if previous is None or timestamp < previous["reserved_at"]:
            raise FinanceError("resolution requires an existing reservation")
        return previous

    def record_event(self, key, kind, cents, *, now, evidence, reverses=None):
        """Record one immutable external estimate, approval, receipt or linked reversal."""
        timestamp = self._time(now)
        _reference(key)
        _reference(evidence)
        _cents(cents, minimum=1 if kind in ("cash", "reversal") else 0)
        if kind not in ("estimate", "approval", "cash", "reversal"):
            raise FinanceError("unknown ledger event kind")
        if kind == "reversal":
            _reference(reverses)
        elif reverses is not None:
            raise FinanceError("only reversals can link to a receipt")

        with self._write() as connection:
            previous = connection.execute("""
                SELECT kind, cents, evidence, reverses FROM financial_events WHERE key = ?
            """, (key,)).fetchone()
            if previous is not None:
                if tuple(previous) != (kind, cents, evidence, reverses):
                    raise FinanceError("event key already used with a different payload")
                return
            if kind in ("cash", "reversal") and connection.execute(
                "SELECT 1 FROM financial_events WHERE kind = ? AND evidence = ?",
                (kind, evidence),
            ).fetchone():
                raise FinanceError("settlement evidence already recorded under a different key")
            before = self._totals(connection)
            if kind == "reversal":
                self._check_reversal(connection, reverses, cents, timestamp)
            connection.execute("""
                INSERT INTO financial_events VALUES (?, ?, ?, ?, ?, ?)
            """, (key, kind, cents, timestamp, evidence, reverses))
            self._handle_break_even_loss(connection, before)

    def record_earned_allocation(self, receipt_key, *, order_ref, acceptance_evidence, now):
        """Classify one whole cleared receipt after independently verified acceptance.

        Trusted offline caller only: authenticate exact order/plan, delivery
        acceptance, net bank allocation, and absence of outstanding refund
        liability first. No shared receipt, partial allocation, or aggregation
        is supported. This journal does not authenticate any evidence itself.
        A dedicated pilot database is excluded until the exact-order settlement
        gate exists. Do not mix generic campaign allocations with pilot orders.
        """
        timestamp = self._time(now)
        for ref in (receipt_key, order_ref, acceptance_evidence):
            _reference(ref)
        with self._write() as connection:
            previous = connection.execute("""
                SELECT order_ref, acceptance_evidence FROM earned_allocations
                WHERE receipt_key = ?
            """, (receipt_key,)).fetchone()
            if previous is not None:
                if tuple(previous) != (order_ref, acceptance_evidence):
                    raise FinanceError("earned receipt already allocated with different evidence")
                return
            if self._pilot_ledger(connection):
                raise FinanceError("pilot earned allocation requires authenticated exact-order settlement")
            receipt = connection.execute("""
                SELECT recorded_at, evidence FROM financial_events
                WHERE key = ? AND kind = 'cash'
            """, (receipt_key,)).fetchone()
            if receipt is None or timestamp < receipt["recorded_at"]:
                raise FinanceError("earned allocation requires a cleared receipt")
            if acceptance_evidence == receipt["evidence"]:
                raise FinanceError("bank evidence is not fulfillment acceptance")
            if connection.execute("""
                SELECT 1 FROM earned_allocations
                WHERE order_ref = ? OR acceptance_evidence = ?
            """, (order_ref, acceptance_evidence)).fetchone():
                raise FinanceError("order or acceptance already allocated")
            connection.execute("""
                INSERT INTO earned_allocations VALUES (?, ?, ?, ?)
            """, (receipt_key, order_ref, acceptance_evidence, timestamp))
            self._update_risk(connection)

    @staticmethod
    def _check_reversal(connection, key, cents, timestamp):
        receipt = connection.execute("""
            SELECT cents, recorded_at FROM financial_events WHERE key = ? AND kind = 'cash'
        """, (key,)).fetchone()
        if receipt is None or timestamp < receipt["recorded_at"]:
            raise FinanceError("reversal requires an earlier cleared receipt")
        reversed_cents = connection.execute("""
            SELECT COALESCE(SUM(cents), 0) FROM financial_events WHERE reverses = ?
        """, (key,)).fetchone()[0]
        if reversed_cents + cents > receipt["cents"]:
            raise FinanceError("reversal exceeds remaining cleared receipt")

    def _handle_break_even_loss(self, connection, before):
        after = self._update_risk(connection)
        if before["verified_cash_break_even"] and not after["verified_cash_break_even"]:
            if self._policy(connection)["monthly_cents"] > INITIAL_CEILING:
                connection.execute("UPDATE budget SET frozen = 1 WHERE singleton = 1")

    def trailing_week(self, *, now):
        """Return recorded seven-day cash flow, not earned revenue or authority.

        Includes unclassified prepayments and cash reversals in this window.
        The historical target flag is retained only as a cash-flow alias.
        Use the separate lifetime earned-allocation and risk gate for budgets.
        """
        end = self._time(now)
        start = _utc(now - timedelta(days=7))
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            events = {
                row["kind"]: row["cents"]
                for row in connection.execute("""
                    SELECT kind, SUM(cents) AS cents FROM financial_events
                    WHERE ? < recorded_at AND recorded_at <= ? GROUP BY kind
                """, (start, end))
            }
            expense, paid = connection.execute("""
                SELECT
                    COALESCE(SUM(CASE WHEN ? < resolved_at AND resolved_at <= ?
                        THEN expense_cents END), 0),
                    COALESCE(SUM(CASE WHEN ? < paid_at AND paid_at <= ?
                        THEN expense_cents END), 0)
                FROM reservations
            """, (start, end, start, end)).fetchone()
        cash = events.get("cash", 0) - events.get("reversal", 0)
        net = cash - paid
        return {
            "start_exclusive": start,
            "end_inclusive": end,
            "estimated_cents": events.get("estimate", 0),
            "approved_cents": events.get("approval", 0),
            "received_cash_cents": cash,
            "expenses_cents": expense,
            "net_cash_cents": net,
            "net_cash_per_day_cents_floor": net // 7,
            "daily_target_cents": 1_000,
            "metric_basis": "recorded_cash_flow_only",
            "authorizes_budget_expansion": False,
            "meets_daily_cash_flow_target": net >= 7_000,
            "meets_daily_cash_target": net >= 7_000,  # legacy cash-flow alias
        }

    def report(self, *, now):
        """Return a consistent snapshot and current period exposures."""
        timestamp = self._time(now)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            policy = self._policy(connection)
            return {
                **self._totals(connection),
                "checked_at": timestamp,
                "peak_risk_cents": policy["peak_risk_cents"],
                "paid_work_frozen": bool(
                    policy["frozen"] or self._legacy_allocation_conflicts(connection)
                    or (policy["monthly_cents"] > INITIAL_CEILING
                        and not self._totals(connection)["verified_cash_break_even"])
                ),
                # First-week cap uses the original commitment cohort.
                "first_week_exposure_cents": self._week_exposure(connection, self.week_end),
                "first_week_observation_cohort_exposure_cents": self._week_observed_exposure(
                    connection, self.week_end),
                "monthly_commitment_cohort_exposure_cents": self._monthly_commitment_cohorts(
                    connection),
                "monthly_exposure_cents": self._month_exposure(connection, timestamp[:7]),
                "limits": {
                    "initial_cents": policy["initial_cents"],
                    "first_week_cents": policy["first_week_cents"],
                    "monthly_cents": policy["monthly_cents"],
                },
            }
