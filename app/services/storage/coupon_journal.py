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
