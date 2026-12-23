"""Confirmed T-Bank receipts, separate from positions and cash movements."""


class CouponJournalMixin:
    @staticmethod
    def _ensure_coupon_journal(conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tbank_coupon_events (
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                account_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                figi TEXT NOT NULL,
                paid_at TEXT NOT NULL,
                currency TEXT NOT NULL,
                amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
                PRIMARY KEY (portfolio_id, account_id, operation_id)
            ) WITHOUT ROWID
        """)

    def merge_coupon_events(self, portfolio_id, account_id, events):
        """Merge a validated page set atomically. Reject conflicting replays."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = (portfolio_id, account_id)
            if not conn.execute(
                "SELECT 1 FROM portfolio_sync WHERE portfolio_id=? AND tbank_account_id=? AND sync_enabled=1",
                scope,
            ).fetchone():
                raise ValueError("Account changed")
            known = dict(
                (op, (figi, paid, currency, minor))
                for op, figi, paid, currency, minor in conn.execute(
                    "SELECT operation_id, figi, paid_at, currency, amount_minor FROM tbank_coupon_events "
                    "WHERE portfolio_id=? AND account_id=?",
                    scope,
                )
            )
            pending = []
            for op, figi, paid, currency, minor in events:
                if op in known:
                    if known[op] != (figi, paid, currency, minor):
                        raise ValueError("Conflicting coupon operation")
                    continue
                known[op] = (figi, paid, currency, minor)
                pending.append((*scope, op, figi, paid, currency, minor))
            conn.executemany(
                "INSERT INTO tbank_coupon_events "
                "(portfolio_id,account_id,operation_id,figi,paid_at,currency,amount_minor) VALUES (?,?,?,?,?,?,?)",
                pending,
            )
            return dict(
                conn.execute(
                    "SELECT figi,SUM(CASE WHEN currency='rub' THEN amount_minor ELSE 0 END) FROM tbank_coupon_events "
                    "WHERE portfolio_id=? AND account_id=? GROUP BY figi",
                    scope,
                )
            )

    def has_coupon_events(self, portfolio_id: int) -> bool:
        with self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM tbank_coupon_events WHERE portfolio_id=? LIMIT 1", (portfolio_id,)
            ).fetchone() is not None

    def currency_overrides(self, portfolio_id: int) -> dict[str, float]:
        """v176 summed native currencies as RUB. Exclude FX until a conversion is verified."""
        with self._connect() as conn:
            return dict(
                conn.execute(
                    """
                SELECT e.figi,SUM(CASE WHEN e.currency='rub' THEN e.amount_minor ELSE 0 END)/100.0
                FROM tbank_coupon_events e JOIN portfolio_sync s
                  ON s.portfolio_id=e.portfolio_id AND s.tbank_account_id=e.account_id
                WHERE e.portfolio_id=? GROUP BY e.figi HAVING MAX(e.currency!='rub')
            """,
                    (portfolio_id,),
                )
            )

    def closed_coupon_total(self, portfolio_id: int) -> float:
        """Active FIGIs already contribute through their table row, including after re-entry."""
        with self._connect() as conn:
            (minor,) = conn.execute(
                """
                SELECT COALESCE(SUM(e.amount_minor),0)
                FROM tbank_coupon_events e JOIN portfolio_sync s
                  ON s.portfolio_id=e.portfolio_id AND s.tbank_account_id=e.account_id
                WHERE e.portfolio_id=? AND e.currency='rub' AND NOT EXISTS (
                    SELECT 1 FROM portfolio_items p WHERE p.portfolio_id=e.portfolio_id
                    AND p.figi=e.figi AND p.source='tbank' AND p.deleted_at IS NULL
                )
            """,
                (portfolio_id,),
            ).fetchone()
        return minor / 100

    @staticmethod
    def _compare_coupons(conn, scope, check):
        """Compare the complete broker window and the lifetime RUB projection separately."""
        if not isinstance(check, tuple):
            return check or "unavailable"
        events, since, until = check
        actual = [tuple(row) for row in conn.execute(
            "SELECT operation_id,figi,paid_at,currency,amount_minor FROM tbank_coupon_events "
            "WHERE portfolio_id=? AND account_id=? AND paid_at>=? AND paid_at<=?",
            (*scope, since, until),
        )]
        if len({row[0] for row in events}) != len(events):
            return "duplicate"
        if set(events) != set(actual):
            return "mismatch"
        if len({row[1:] for row in actual}) != len(actual):
            # Distinct IDs can be legitimate split payments. Never delete them.
            return "possible_duplicate"
        projected = conn.execute("""
            SELECT p.figi, c.coupons_total,
                   SUM(CASE WHEN e.currency='rub' THEN e.amount_minor ELSE 0 END),
                   MAX(CASE WHEN e.currency!='rub' THEN 1 ELSE 0 END)
            FROM portfolio_items p
            LEFT JOIN tbank_coupon_events e ON e.portfolio_id=p.portfolio_id
                AND e.account_id=? AND e.figi=p.figi
            LEFT JOIN tbank_coupons c ON c.portfolio_id=p.portfolio_id AND c.figi=p.figi
            WHERE p.portfolio_id=? AND p.source='tbank' AND p.deleted_at IS NULL
            GROUP BY p.id
        """, (scope[1], scope[0]))
        seen = set()
        for figi, total, minor, fx in projected:
            if figi and figi in seen and minor:
                return "possible_duplicate"
            seen.add(figi)
            # For mixed currencies the UI uses the RUB-only journal override.
            if not fx and round((total or 0) * 100) != minor:
                return "projection"
        return "ok"

    def reconcile_coupons(self, pid, account, check, now):
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = (pid, account)
            if not conn.execute(
                "SELECT 1 FROM portfolio_sync WHERE portfolio_id=? AND tbank_account_id=? AND sync_enabled=1",
                scope,
            ).fetchone():
                return "unavailable", False
            status = self._compare_coupons(conn, scope, check)
            if status == "unavailable":
                # An incomplete page cannot clear or re-arm an existing incident.
                prior = conn.execute(
                    "SELECT status FROM coupon_checks WHERE portfolio_id=? AND account_id=?", scope
                ).fetchone()
                if prior and prior[0] not in ("ok", "unavailable"):
                    return status, False
            conn.execute("""
                INSERT INTO coupon_checks(portfolio_id,account_id,checked_at,status) VALUES(?,?,?,?)
                ON CONFLICT(portfolio_id) DO UPDATE SET
                    notified=CASE WHEN account_id=excluded.account_id AND status=excluded.status
                                  THEN notified ELSE 0 END,
                    account_id=excluded.account_id,checked_at=excluded.checked_at,status=excluded.status
            """, (*scope, now, status))
            sent = conn.execute("SELECT notified FROM coupon_checks WHERE portfolio_id=?", (pid,)).fetchone()[0]
            return status, status not in ("ok", "unavailable") and not sent

    def coupon_check_status(self, pid):
        with self._connect() as conn:
            row = conn.execute("""
                SELECT c.status,c.checked_at FROM coupon_checks c JOIN portfolio_sync s
                ON s.portfolio_id=c.portfolio_id AND s.tbank_account_id=c.account_id
                WHERE c.portfolio_id=?
            """, (pid,)).fetchone()
            return {"status": row[0], "checked_at": row[1]} if row else None

    def mark_coupon_check_sent(self, pid, account, now):
        with self._connect() as conn:
            conn.execute("UPDATE coupon_checks SET notified=1 WHERE portfolio_id=? AND account_id=? AND checked_at=?",
                         (pid, account, now))
