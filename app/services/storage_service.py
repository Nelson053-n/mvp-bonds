import json
import logging
import os
import sqlite3
from pathlib import Path

from app.config import settings
from app.services.storage.coupon_journal import CouponJournalMixin
from app.services.storage.items import ItemsMixin
from app.services.storage.mail import MailMixin
from app.services.storage.ofz import OfzMixin
from app.services.storage.portfolios import PortfoliosMixin
from app.services.storage.users import UsersMixin
from app.services.storage.accounting import AccountingMixin

logger = logging.getLogger(__name__)


class StorageService(CouponJournalMixin, AccountingMixin, ItemsMixin, MailMixin, OfzMixin, PortfoliosMixin, UsersMixin):
    def __init__(self) -> None:
        self.db_path = Path(settings.sqlite_db_path)
        self._ensure_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        # bcrypt вынесен в пул потоков (perf/bcrypt-threadpool): записи в БД
        # теперь могут идти из нескольких рабочих потоков. Без busy_timeout
        # второй писатель получал бы SQLITE_BUSY мгновенно; ждём снятия блокировки.
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def checkpoint(self) -> None:
        """No-op: DELETE journal mode has no WAL to checkpoint."""
        pass

    def _ensure_db(self) -> None:
        import logging
        import uuid
        import secrets
        from datetime import datetime, timezone

        logger = logging.getLogger(__name__)

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            # Create users table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

            # Create portfolios table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    share_token TEXT UNIQUE,
                    share_password_hash TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    portfolio_id INTEGER REFERENCES portfolios(id) ON DELETE CASCADE,
                    ticker TEXT NOT NULL,
                    instrument_type TEXT NOT NULL
                        CHECK(instrument_type IN ('stock', 'bond')),
                    quantity REAL NOT NULL,
                    purchase_price REAL NOT NULL,
                    manual_coupon REAL,
                    company_rating TEXT,
                    purchase_date TEXT
                )
                """
            )
            # Versioned, incremental migrations (ALTER TABLE / CREATE INDEX).
            # Base CREATE TABLE IF NOT EXISTS stay above; schema-mutating
            # steps live in _run_migrations, tracked by schema_version.
            self._run_migrations(conn)

            # Bootstrap user #1 if no users exist
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if user_count == 0:
                now = datetime.now(timezone.utc).isoformat()
                import bcrypt

                # Generate admin password
                admin_password = secrets.token_urlsafe(12)
                password_hash = bcrypt.hashpw(
                    admin_password.encode(), bcrypt.gensalt()
                ).decode()

                # Create admin user
                # is_admin=1 явно: миграция, которая проставляет его по имени
                # «admin», на свежей БД отрабатывает ДО этой вставки — первый
                # пользователь оставался в БД не-админом (вскрылось, когда права
                # стали читаться из БД, а не из токена — аудит M5).
                cursor = conn.execute(
                    "INSERT INTO users (username, password_hash, created_at, is_admin) VALUES (?, ?, ?, 1)",
                    ("admin", password_hash, now),
                )
                admin_user_id = cursor.lastrowid

                # Create default portfolio
                conn.execute(
                    "INSERT INTO portfolios (user_id, name, created_at) VALUES (?, ?, ?)",
                    (admin_user_id, "Основной", now),
                )

                # Migrate existing portfolio_items to default portfolio
                conn.execute(
                    "UPDATE portfolio_items SET portfolio_id = ? WHERE portfolio_id IS NULL",
                    (1,),
                )

                conn.commit()
                self._write_bootstrap_admin_password(admin_password)
            else:
                conn.commit()


    # Latest schema version. Bump and append a (N, self._migration_vN) pair to
    # the `migrations` list in _run_migrations when adding new schema changes.
    SCHEMA_VERSION = 30

    def _get_schema_version(self, conn: sqlite3.Connection) -> int:
        """Read the current schema version, creating the tracking table if absent.

        Returns 0 for a brand-new DB (no schema_version row yet)."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL
            )
            """
        )
        row = conn.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()
        return row[0] if row else 0

    def _set_schema_version(self, conn: sqlite3.Connection, version: int) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO schema_version (id, version) VALUES (1, ?)",
            (version,),
        )

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Apply ordered, numbered migrations exactly once, in ascending order.

        Each migration is idempotent. Pre-existing production DBs (created before
        versioning) start at version 0 and get the full baseline applied as v1 -
        a no-op on an already-complete schema thanks to IF NOT EXISTS / try-except.
        """
        current = self._get_schema_version(conn)

        migrations = [
            (1, self._migration_v1),
            (2, self._migration_v2),
            (3, self._migration_v3),
            (4, self._migration_v4),
            (5, self._migration_v5),
            (6, self._migration_v6),
            (7, self._migration_v7),
            (8, self._migration_v8),
            (9, self._migration_v9),
            (10, self._migration_v10),
            (11, self._migration_v11),
            (12, self._migration_v12),
            (13, self._migration_v13),
            (14, self._migration_v14),
            (15, self._migration_v15),
            (16, self._migration_v16),
            (17, self._migration_v17),
            (18, self._migration_v18),
            (19, self._migration_v19),
            (20, self._migration_v20),
            (21, self._migration_v21),
            (22, self._migration_v22),
            (23, self._migration_v23),
            (24, self._migration_v24),
            (25, self._migration_v25),
            (26, self._migration_v26),
            (27, self._migration_v27),
            (28, self._migration_v28),
            (29, self._migration_v29),
            (30, self._migration_v30),
        ]

        for version, migrate in migrations:
            if version <= current:
                continue
            migrate(conn)
            self._set_schema_version(conn, version)
            conn.commit()
            current = version
            logger.info("AUDIT migration applied: v%d", version)

    def _migration_v30(self, conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS tbank_sale_reports (
            portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
            account_id TEXT NOT NULL, asset_uid TEXT NOT NULL, evidence TEXT NOT NULL,
            PRIMARY KEY(portfolio_id,account_id,asset_uid))""")

    def _migration_v29(self, conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS tbank_sales (
            portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
            account_id TEXT NOT NULL, since TEXT NOT NULL, movement_ids TEXT NOT NULL,
            items TEXT NOT NULL, PRIMARY KEY(portfolio_id,account_id))""")

    def _migration_v28(self, conn: sqlite3.Connection) -> None:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tbank_redemptions)")}
        for name in ("sale_minor", "name", "isin", "aliases"):
            if name not in cols:
                kind = "INTEGER NOT NULL DEFAULT 0" if name == "sale_minor" else "TEXT"
                conn.execute(f"ALTER TABLE tbank_redemptions ADD COLUMN {name} {kind}")

    def _migration_v27(self, conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS tbank_redemptions (
            portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
            account_id TEXT NOT NULL, figi TEXT NOT NULL, ticker TEXT NOT NULL,
            operation_id TEXT NOT NULL, redeemed_at TEXT NOT NULL,
            cost_minor INTEGER NOT NULL, fee_minor INTEGER NOT NULL, principal_minor INTEGER NOT NULL,
            PRIMARY KEY(portfolio_id, account_id, operation_id),
            UNIQUE(portfolio_id, account_id, figi)
        )""")

    def _migration_v26(self, conn: sqlite3.Connection) -> None:
        if "source" not in {r[1] for r in conn.execute("PRAGMA table_info(coupon_history)")}:
            conn.execute("""ALTER TABLE coupon_history ADD COLUMN source TEXT NOT NULL DEFAULT 'unknown'
                            CHECK(source IN ('unknown', 'auto', 'manual'))""")

    def _migration_v25(self, conn: sqlite3.Connection) -> None:
        for table, col in (("pro_payments", "refunded_minor"), ("pro_payments", "review_required"),
                           ("mail_messages", "archived")):
            if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_mail_archive
                        ON mail_messages(mailbox,direction,archived,id)""")
        conn.execute("""UPDATE pro_payments SET refunded_minor=round(amount*100),
                        review_required=(plan!='donation')
                        WHERE status='refunded' AND refunded_minor=0""")

    def _migration_v24(self, conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS pro_grants (
            payment_id TEXT PRIMARY KEY REFERENCES pro_payments(payment_id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            start_on TEXT NOT NULL, end_on TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS pro_grants_user ON pro_grants(user_id, end_on)")

    def _migration_v23(self, conn: sqlite3.Connection) -> None:
        """Give every rate-limit row its own expiry timestamp."""
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(rate_limits)")}
        expires_at = columns.get("expires_at")
        if expires_at is not None and expires_at[3]:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rate_limits_expires "
                "ON rate_limits(expires_at)"
            )
            return

        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE rate_limits_v23 (
                key TEXT NOT NULL,
                window_start INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 1,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (key, window_start)
            )
            """
        )
        legacy_expiry = """
            CASE
                WHEN key LIKE 'test-entry:%' THEN window_start
                WHEN key LIKE 'calendar:%'
                  OR key LIKE 'alert-close:%'
                  OR key LIKE 'manual_payments:%' THEN window_start + 60
                WHEN key LIKE 'login:%'
                  OR key LIKE 'refresh_ratings:%' THEN window_start + 300
                WHEN key LIKE 'reset:%'
                  OR key LIKE 'reset_confirm:%'
                  OR key LIKE 'share_pw:%'
                  OR key LIKE 'tg_link:%'
                  OR key LIKE 'forgot:ip:%' THEN window_start + 900
                ELSE window_start + 3600
            END
        """
        if expires_at is None:
            conn.execute(
                f"""
                INSERT INTO rate_limits_v23 (key, window_start, count, expires_at)
                SELECT key, window_start, count, {legacy_expiry}
                FROM rate_limits
                """
            )
        else:
            conn.execute(
                f"""
                INSERT INTO rate_limits_v23 (key, window_start, count, expires_at)
                SELECT key, window_start, count, COALESCE(expires_at, {legacy_expiry})
                FROM rate_limits
                """
            )
        conn.execute("DROP TABLE rate_limits")
        conn.execute("ALTER TABLE rate_limits_v23 RENAME TO rate_limits")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rate_limits_window "
            "ON rate_limits(window_start)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rate_limits_expires "
            "ON rate_limits(expires_at)"
        )

    def _migration_v22(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS coupon_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                checked_at TEXT NOT NULL, status TEXT NOT NULL, sync_status TEXT NOT NULL,
                mismatches INTEGER, duplicates INTEGER, possible_duplicates INTEGER,
                notification TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS coupon_history_page ON coupon_history(portfolio_id,id)")

    def _migration_v21(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS coupon_checks (
                portfolio_id INTEGER PRIMARY KEY REFERENCES portfolios(id) ON DELETE CASCADE,
                account_id TEXT NOT NULL, checked_at TEXT NOT NULL,
                status TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0
            )
        """)

    def _migration_v20(self, conn: sqlite3.Connection) -> None:
        # Legacy totals cannot be converted to broker operation IDs.
        self._ensure_coupon_journal(conn)

    def _migration_v19(self, conn: sqlite3.Connection) -> None:
        conn.execute('''CREATE TABLE IF NOT EXISTS alert_archive (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            scope TEXT NOT NULL, event_key TEXT NOT NULL, message TEXT NOT NULL,
            closed TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            UNIQUE(user_id, scope, event_key))''')

    def _migration_v18(self, conn: sqlite3.Connection) -> None:
        if 'fx_details' not in {r[1] for r in conn.execute('PRAGMA table_info(manual_operations)')}:
            conn.execute('ALTER TABLE manual_operations ADD COLUMN fx_details TEXT')

    def _migration_v17(self, conn: sqlite3.Connection) -> None:
        conn.execute('''CREATE TABLE IF NOT EXISTS otc_forecast (
            item_id INTEGER NOT NULL REFERENCES portfolio_items(id) ON DELETE CASCADE,
            due TEXT NOT NULL, coupon TEXT NOT NULL, principal TEXT NOT NULL,
            PRIMARY KEY(item_id, due))''')

    def _migration_v16(self, conn: sqlite3.Connection) -> None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(manual_operations)")}
        if "amortization_before" not in columns:
            conn.execute("ALTER TABLE manual_operations ADD COLUMN amortization_before TEXT")

    def _migration_v15(self, conn: sqlite3.Connection) -> None:
        """v15 — attempts у кодов сброса и ящик-источник у писем.

        `password_reset_codes.attempts` есть в CREATE TABLE, но отдельной
        миграции для старых баз не было: на проде (база восстановлена из
        старой копии) /auth/forgot-password падал с «table
        password_reset_codes has no column named attempts» — сброс пароля не
        работал вовсе. Вторая колонка нужна, чтобы в админке было видно, на
        какой из двух ящиков пришло письмо.
        """
        for table, column, ddl in (
            ("password_reset_codes", "attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("mail_messages", "mailbox", "TEXT NOT NULL DEFAULT 'support'"),
        ):
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _migration_v14(self, conn: sqlite3.Connection) -> None:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS manual_accounts (
                portfolio_id INTEGER PRIMARY KEY REFERENCES portfolios(id) ON DELETE CASCADE,
                started_on TEXT NOT NULL,
                basis TEXT NOT NULL CHECK(basis IN ('current','purchase'))
            );
            CREATE TABLE IF NOT EXISTS manual_operations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portfolio_id INTEGER NOT NULL REFERENCES manual_accounts(portfolio_id) ON DELETE CASCADE,
                item_id INTEGER REFERENCES portfolio_items(id),
                kind TEXT NOT NULL,
                event_date TEXT NOT NULL,
                amount_minor INTEGER NOT NULL CHECK(amount_minor >= 0),
                quantity TEXT NOT NULL DEFAULT '0',
                source TEXT NOT NULL,
                external_key TEXT,
                UNIQUE(portfolio_id, external_key)
            );
            CREATE INDEX IF NOT EXISTS idx_manual_operations_date
            ON manual_operations(portfolio_id, event_date, id);
        ''')

    def _migration_v1(self, conn: sqlite3.Connection) -> None:
        """v1 — add-column migrations on the original three tables
        (portfolios, portfolio_items, users). Fully idempotent: pre-existing
        prod DBs already have these columns, so each ALTER is a try/except no-op."""
        # Migrations for portfolios table
        for col, col_def in [
            ("share_expires_at", "INTEGER"),  # UNIX timestamp, NULL = never expires
        ]:
            try:
                conn.execute(
                    f"ALTER TABLE portfolios ADD COLUMN {col} {col_def}"
                )
            except sqlite3.OperationalError:
                pass

        # Migrations for existing databases
        for col, col_def in [
            ("manual_coupon", "REAL"),
            ("company_rating", "TEXT"),
            ("manual_coupon_rate", "REAL"),
            ("portfolio_id", "INTEGER"),
            ("snapshot_coupon_rate", "REAL"),  # MOEX market coupon rate for risk calc
            ("deleted_at", "TEXT"),  # soft-delete timestamp (ISO 8601)
            ("figi", "TEXT"),  # T-Bank instrument id, links position to operations journal
            ("purchase_date", "TEXT"),  # ISO date (YYYY-MM-DD); NULL = unknown (optional)
            ("custom_name", "TEXT"),   # user-set name for off-exchange (source='custom') items
            ("custom_price", "REAL"),  # user-set current price for source='custom' items
            ("custom_nominal", "REAL"),      # nominal of off-exchange bond (source='custom')
            ("custom_coupon_freq", "INTEGER"),  # coupon payments per year (2/4/12)
            ("custom_maturity", "TEXT"),     # maturity date ISO (optional)
            ("manual_rating", "TEXT"),       # user-set credit rating; overrides auto snapshot rating
        ]:
            try:
                conn.execute(
                    f"ALTER TABLE portfolio_items ADD COLUMN {col} {col_def}"
                )
            except sqlite3.OperationalError:
                pass

        # Migrate users table
        try:
            conn.execute(
                "ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute("UPDATE users SET is_admin = 1 WHERE username = 'admin'")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE users ADD COLUMN tg_chat_id TEXT")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE users ADD COLUMN coupon_notif_enabled INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE users ADD COLUMN coupon_notif_days INTEGER NOT NULL DEFAULT 3")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE users ADD COLUMN last_login TEXT")
        except sqlite3.OperationalError:
            pass

        # Pro tier (freemium). is_pro flag + optional expiry (ISO date/None=lifetime).
        # On first add, grant Pro to all existing (early-adopter) users.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN is_pro INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE users SET is_pro = 1")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE users ADD COLUMN pro_until TEXT")
        except sqlite3.OperationalError:
            pass

    def _migration_v2(self, conn: sqlite3.Connection) -> None:
        """v2 — create all auxiliary tables introduced over the app's lifetime.
        Idempotent via CREATE TABLE IF NOT EXISTS."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS coupon_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                item_id INTEGER NOT NULL REFERENCES portfolio_items(id) ON DELETE CASCADE,
                coupon_date TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE(item_id, coupon_date)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_snapshots (
                item_id INTEGER PRIMARY KEY,
                last_price REAL NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rate_limits (
                key TEXT NOT NULL,
                window_start INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 1,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (key, window_start)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                item_id INTEGER NOT NULL REFERENCES portfolio_items(id) ON DELETE CASCADE,
                ticker TEXT NOT NULL,
                alert_type TEXT NOT NULL CHECK(alert_type IN ('above', 'below')),
                target_price REAL NOT NULL,
                triggered INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                triggered_at TEXT
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                snapshot_date TEXT NOT NULL,
                total_value REAL NOT NULL DEFAULT 0,
                total_cost REAL NOT NULL DEFAULT 0,
                securities_value REAL,
                UNIQUE(portfolio_id, snapshot_date)
            )
            """
        )
        # total_value = securities + cash; securities_value = securities only
        # (NULL for snapshots taken before this column existed).
        try:
            conn.execute("ALTER TABLE portfolio_snapshots ADD COLUMN securities_value REAL")
        except sqlite3.OperationalError:
            pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                ticker TEXT NOT NULL,
                instrument_type TEXT NOT NULL DEFAULT 'bond',
                note TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, ticker, instrument_type)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS rating_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                rating TEXT NOT NULL,
                source TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS waitlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
        """)

        # Pro payments (YooKassa) — for NPD bookkeeping ("Мой налог" by hand).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pro_payments (
                payment_id TEXT PRIMARY KEY,
                user_id INTEGER,
                username TEXT,
                plan TEXT,
                amount REAL,
                status TEXT,
                receipt_done INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_sync (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portfolio_id INTEGER NOT NULL UNIQUE REFERENCES portfolios(id) ON DELETE CASCADE,
                tbank_token_enc TEXT NOT NULL,
                tbank_token_prefix TEXT NOT NULL,
                tbank_account_id TEXT NOT NULL,
                bonds_only INTEGER NOT NULL DEFAULT 0,
                sync_enabled INTEGER NOT NULL DEFAULT 1,
                last_sync_at TEXT,
                last_sync_error TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS tbank_coupons (
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                figi TEXT NOT NULL,
                coupons_total REAL NOT NULL DEFAULT 0,
                first_buy_date TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (portfolio_id, figi)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                action TEXT NOT NULL,
                target_type TEXT,
                target_id INTEGER,
                details TEXT,
                ip_address TEXT,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS benchmark_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                benchmark TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                value REAL NOT NULL,
                UNIQUE(benchmark, snapshot_date)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS password_reset_codes (
                code TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

    def _migration_v3(self, conn: sqlite3.Connection) -> None:
        """v3 — late add-column migrations (portfolio_items.source,
        portfolio_sync cash columns) and all index creation. Idempotent."""
        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_password_reset_codes_expires "
                "ON password_reset_codes(expires_at)"
            )
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_benchmark_snapshots_lookup "
                "ON benchmark_snapshots(benchmark, snapshot_date)"
            )
        except sqlite3.OperationalError:
            pass

        # Migrations for portfolio_items — add source column
        for col, col_def in [
            ("source", "TEXT NOT NULL DEFAULT 'manual'"),
        ]:
            try:
                conn.execute(
                    f"ALTER TABLE portfolio_items ADD COLUMN {col} {col_def}"
                )
            except sqlite3.OperationalError:
                pass

        # Migrations for portfolio_sync — cash balance JSON
        for col, col_def in [
            ("cash_balance", "TEXT"),
            ("cash_updated_at", "TEXT"),
            ("last_operations_sync_at", "TEXT"),  # last GetOperations fetch (ISO)
        ]:
            try:
                conn.execute(
                    f"ALTER TABLE portfolio_sync ADD COLUMN {col} {col_def}"
                )
            except sqlite3.OperationalError:
                pass

        # Create indices
        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portfolio_items_portfolio_id "
                "ON portfolio_items(portfolio_id)"
            )
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portfolios_user_id "
                "ON portfolios(user_id)"
            )
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portfolios_share_token "
                "ON portfolios(share_token)"
            )
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_snapshots_portfolio_date "
                "ON portfolio_snapshots(portfolio_id, snapshot_date)"
            )
        except sqlite3.OperationalError:
            pass

        for idx_sql in [
            "CREATE INDEX IF NOT EXISTS idx_items_ticker ON portfolio_items(ticker)",
            "CREATE INDEX IF NOT EXISTS idx_coupon_notif_item ON coupon_notifications(item_id)",
            "CREATE INDEX IF NOT EXISTS idx_alerts_item_id ON price_alerts(item_id)",
            "CREATE INDEX IF NOT EXISTS idx_alerts_user_triggered ON price_alerts(user_id, triggered)",
            "CREATE INDEX IF NOT EXISTS idx_watchlist_user ON watchlist(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_rate_limits_window ON rate_limits(window_start)",
            "CREATE INDEX IF NOT EXISTS idx_rating_history_ticker_source ON rating_history(ticker, source, recorded_at)",
            "CREATE INDEX IF NOT EXISTS idx_portfolio_sync_enabled ON portfolio_sync(sync_enabled)",
            "CREATE INDEX IF NOT EXISTS idx_audit_log_admin ON admin_audit_log(admin_user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_audit_log_created ON admin_audit_log(created_at)",
        ]:
            try:
                conn.execute(idx_sql)
            except sqlite3.OperationalError:
                pass

    def _migration_v4(self, conn: sqlite3.Connection) -> None:
        """v4 — cross-process advisory lock table for broker syncs. Idempotent."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_locks (
                portfolio_id INTEGER PRIMARY KEY REFERENCES portfolios(id) ON DELETE CASCADE,
                acquired_at INTEGER NOT NULL
            )
            """
        )

    def _migration_v5(self, conn: sqlite3.Connection) -> None:
        """v5 — dedup keys for one-shot notifications (price drop / rating change).
        Idempotent."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_notifications (
                key TEXT PRIMARY KEY,
                sent_at TEXT NOT NULL
            )
            """
        )

    def _migration_v6(self, conn: sqlite3.Connection) -> None:
        """v6 — флаг «Telegram отвязали за пользователя, а не он сам».

        В поле лежал @username, который Bot API не резолвит; адрес обнулили,
        и человеку надо показать в интерфейсе, почему уведомления пропали.
        Отличает его от большинства, у кого chat_id пуст просто потому, что
        Telegram никогда не подключали. Идемпотентна.
        """
        try:
            conn.execute(
                "ALTER TABLE users ADD COLUMN tg_chat_id_reset INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass

    def _migration_v7(self, conn: sqlite3.Connection) -> None:
        """v7 — одноразовые коды привязки Telegram через t.me/<бот>?start=link_<код>.

        Раньше chat_id вводили руками, и к своему аккаунту можно было привязать
        чужой чат — бот писал туда от имени bondai (аудит 12.10.2026, M2).
        Код доказывает, что пользователь сам открыл бота в этом чате.
        """
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tg_link_nonces (
                nonce TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            )
            """
        )

    def _migration_v8(self, conn: sqlite3.Connection) -> None:
        """v8 — версия токенов пользователя: смена/сброс пароля отзывает выданные JWT.

        Раньше токен жил свои 72 часа при любой смене пароля — после захвата
        аккаунта сброс пароля жертвой атакующего не выкидывал (аудит
        12.10.2026, M5). Идемпотентна.
        """
        try:
            conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass

    def _migration_v9(self, conn: sqlite3.Connection) -> None:
        """v9 — обращения пользователей в техподдержку (раздел админки)."""
        conn.execute(
            """CREATE TABLE IF NOT EXISTS support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                handled_at TEXT
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets(status, created_at)"
        )

    def _migration_v12(self, conn: sqlite3.Connection) -> None:
        """v12 — отметка «отвечено» у входящих писем (ставится при отправке ответа из админки)."""
        try:
            conn.execute("ALTER TABLE mail_messages ADD COLUMN answered INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass

    def _migration_v13(self, conn: sqlite3.Connection) -> None:
        """v13 — ответы поддержки на обращения: пользователь видит их в приложении
        (read_at пуст, пока он не открыл вкладку «Поддержка»)."""
        conn.execute(
            """CREATE TABLE IF NOT EXISTS support_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_replies_ticket ON support_replies(ticket_id, read_at)"
        )

    def _migration_v11(self, conn: sqlite3.Connection) -> None:
        """v11 — почта поддержки: входящие (IMAP) и исходящие ответы (встроенный клиент в админке).

        Уникальность (direction, msg_id): повторная синхронизация того же письма
        не плодит дубли. msg_id — заголовок Message-ID."""
        conn.execute(
            """CREATE TABLE IF NOT EXISTS mail_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL,
                msg_id TEXT,
                from_addr TEXT NOT NULL DEFAULT '',
                to_addr TEXT NOT NULL DEFAULT '',
                cc TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                in_reply_to TEXT,
                date TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_mail_dir_msgid ON mail_messages(direction, msg_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mail_dir_date ON mail_messages(direction, date DESC)"
        )

    def _migration_v10(self, conn: sqlite3.Connection) -> None:
        """v10 — история торгов ОФЗ и кривая бескупонной доходности (страницы /ofz).

        Ключ (secid, tradedate) / (tradedate, period): повторная загрузка того же
        дня перезаписывает строку, а не плодит дубли. duration хранится в днях,
        как её отдаёт MOEX."""
        conn.execute(
            """CREATE TABLE IF NOT EXISTS ofz_daily (
                secid TEXT NOT NULL,
                tradedate TEXT NOT NULL,
                close REAL,
                yieldclose REAL,
                duration REAL,
                numtrades INTEGER,
                value REAL,
                zspread REAL,
                facevalue REAL,
                iricpiclose REAL,
                beiclose REAL,
                PRIMARY KEY (secid, tradedate)
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ofz_daily_tradedate ON ofz_daily(tradedate)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS ofz_curve_daily (
                tradedate TEXT NOT NULL,
                period REAL NOT NULL,
                value REAL,
                PRIMARY KEY (tradedate, period)
            )"""
        )

    def _write_bootstrap_admin_password(self, password: str) -> None:
        """Write the bootstrap admin password to a 0600 file next to the DB.

        Avoids leaking the credential into the logger (and any log aggregator).
        Operator should delete the file after the first successful login.
        """
        path = self.db_path.parent / "admin_password.txt"
        try:
            # O_EXCL to avoid silently overwriting an existing operator-written file
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, f"admin\n{password}\n".encode())
            finally:
                os.close(fd)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            logger.warning(
                "Admin user created. Credentials written to %s (mode 0600). "
                "Login as 'admin', change the password, then delete this file.",
                path,
            )
        except OSError as e:
            # Fallback: stdout only, never the structured logger
            print(
                f"[BOOTSTRAP] Admin user created. Username: admin  Password: {password}\n"
                f"[BOOTSTRAP] Failed to persist to {path}: {e}. Save this password now.",
                flush=True,
            )


    # ── Price snapshots ─────────────────────────────────────────────────────

    def get_price_snapshot(self, item_id: int) -> float | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_price FROM price_snapshots WHERE item_id = ?",
                (item_id,),
            ).fetchone()
        return float(row[0]) if row else None

    def upsert_price_snapshot(self, item_id: int, price: float) -> None:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO price_snapshots (item_id, last_price, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                    last_price = excluded.last_price,
                    updated_at = excluded.updated_at
                """,
                (item_id, price, now),
            )
            conn.commit()

    def delete_price_snapshot(self, item_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM price_snapshots WHERE item_id = ?", (item_id,)
            )
            conn.commit()

    # ── App settings (key-value) ────────────────────────────────────────────

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            conn.commit()

    def get_all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM app_settings"
            ).fetchall()
        return {row[0]: row[1] for row in rows}


    def check_rate_limit(self, key: str, window_seconds: int, max_count: int) -> bool:
        """Returns True if request is allowed, False if rate-limited. Atomically increments counter."""
        import time
        now = int(time.time())
        window_start = now - (now % window_seconds)
        expires_at = window_start + window_seconds
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Every row is removed according to its own window, never the caller's.
            conn.execute("DELETE FROM rate_limits WHERE expires_at <= ?", (now,))
            row = conn.execute(
                "SELECT count FROM rate_limits WHERE key = ? AND window_start = ?",
                (key, window_start)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO rate_limits (key, window_start, count, expires_at) "
                    "VALUES (?, ?, 1, ?)",
                    (key, window_start, expires_at)
                )
                conn.commit()
                return True
            if row[0] >= max_count:
                conn.commit()
                return False
            conn.execute(
                "UPDATE rate_limits SET count = count + 1 WHERE key = ? AND window_start = ?",
                (key, window_start)
            )
            conn.commit()
            return True

    def is_rate_limited(self, key: str, window_seconds: int, max_count: int) -> bool:
        """Исчерпан ли лимит в текущем окне — без увеличения счётчика."""
        import time
        now = int(time.time())
        window_start = now - (now % window_seconds)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count FROM rate_limits WHERE key = ? AND window_start = ?",
                (key, window_start)
            ).fetchone()
        return row is not None and row[0] >= max_count

    # ── Password reset codes ────────────────────────────────────────────────

    def insert_password_reset_code(self, code: str, user_id: int, expires_at: int) -> None:
        """Store a fresh reset code; overwrites any prior code with the same value."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO password_reset_codes (code, user_id, expires_at, attempts) "
                "VALUES (?, ?, ?, 0)",
                (code, user_id, expires_at),
            )
            conn.commit()

    def reset_code_exists(self, code: str) -> bool:
        """Занят ли код (у любого пользователя) — код в таблице первичный ключ."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM password_reset_codes WHERE code = ?", (code,)
            ).fetchone() is not None

    def consume_password_reset_code(self, code: str, user_id: int, now_ts: int, max_attempts: int = 5) -> int | None:
        """Atomically consume a valid (non-expired) code of THIS user. Returns user_id or None.

        Single-use: row is deleted on success so concurrent confirms can't reuse it.
        Код сверяется только среди кодов указанного пользователя.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM password_reset_codes WHERE expires_at < ?", (now_ts,))
            row = conn.execute(
                "DELETE FROM password_reset_codes WHERE code = ? AND user_id = ? AND expires_at >= ? "
                "RETURNING user_id",
                (code, user_id, now_ts),
            ).fetchone()
            # Count a miss before releasing the same write lock used to compare the code.
            if not row:
                conn.execute("UPDATE password_reset_codes SET attempts=attempts+1 WHERE user_id=?", (user_id,))
                conn.execute("DELETE FROM password_reset_codes WHERE user_id=? AND attempts>=?", (user_id, max_attempts))
            conn.commit()
            return int(row[0]) if row else None

    def burn_password_reset_attempts(self, user_id: int, max_attempts: int, now_ts: int) -> int:
        """Increment attempts on the user's live codes; delete any that hit max_attempts.

        Returns number of codes invalidated by this call. Used after a failed
        /reset-password: the user's in-flight codes die after enough wrong
        tries from any source. Только коды этого пользователя — раньше любые
        5 неудач гасили коды сброса ВСЕХ пользователей (аудит 12.10.2026).
        """
        with self._connect() as conn:
            conn.execute("DELETE FROM password_reset_codes WHERE expires_at < ?", (now_ts,))
            conn.execute(
                "UPDATE password_reset_codes SET attempts = attempts + 1 WHERE user_id = ? AND expires_at >= ?",
                (user_id, now_ts),
            )
            cur = conn.execute(
                "DELETE FROM password_reset_codes WHERE attempts >= ?",
                (max_attempts,),
            )
            conn.commit()
            return cur.rowcount or 0

    # ── Admin ───────────────────────────────────────────────────────────────


    def write_audit_log(
        self,
        admin_user_id: int,
        action: str,
        target_type: str | None,
        target_id: int | None,
        details: str | None,
        ip_address: str | None,
    ) -> None:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO admin_audit_log
                   (admin_user_id, action, target_type, target_id, details, ip_address, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (admin_user_id, action, target_type, target_id, details, ip_address, now),
            )
            conn.commit()

    def get_audit_log(self, limit: int = 100, offset: int = 0) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT a.id, a.admin_user_id, u.username AS admin_username,
                          a.action, a.target_type, a.target_id,
                          a.details, a.ip_address, a.created_at
                   FROM admin_audit_log a
                   LEFT JOIN users u ON u.id = a.admin_user_id
                   ORDER BY a.id DESC
                   LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
        return [
            {
                "id": int(row[0]),
                "admin_user_id": int(row[1]),
                "admin_username": row[2],
                "action": row[3],
                "target_type": row[4],
                "target_id": int(row[5]) if row[5] is not None else None,
                "details": row[6],
                "ip_address": row[7],
                "created_at": row[8],
            }
            for row in rows
        ]

    # ── Backups ─────────────────────────────────────────────────────────────

    def _backup_dir(self) -> Path:
        return Path(self.db_path).parent / "backups"

    def create_backup(self, label: str = "manual") -> str:
        import shutil
        from datetime import datetime, timezone
        db_path = Path(self.db_path)
        backup_dir = self._backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        filename = f"portfolio_{stamp}_{label}.db"
        shutil.copy2(db_path, backup_dir / filename)
        logger.info("Backup created: %s", filename)
        self._prune_backups()
        return filename

    def _prune_backups(self) -> None:
        try:
            keep = int(self.get_setting("backup_keep_count", "30"))
        except ValueError:
            keep = 30
        # Prune only daily/manual backups; startup backups rotate separately
        # (see _backup_db_on_startup) and must not be evicted here.
        backups = sorted(
            b for b in self._backup_dir().glob("portfolio_*.db")
            if not b.name.endswith("_startup.db")
        )
        for old in backups[:-keep]:
            old.unlink()
            logger.info("Old backup removed: %s", old.name)

    def get_backups(self) -> list[dict]:
        backup_dir = self._backup_dir()
        if not backup_dir.exists():
            return []
        backups = sorted(backup_dir.glob("portfolio_*.db"), reverse=True)
        result = []
        for p in backups:
            stat = p.stat()
            result.append({
                "filename": p.name,
                "size": stat.st_size,
                "created_at": p.name.split("_")[1] + "_" + p.name.split("_")[2] if len(p.name.split("_")) >= 3 else "",
            })
        return result

    def delete_backup(self, filename: str) -> bool:
        path = self._backup_dir() / filename
        if not path.exists() or path.parent != self._backup_dir():
            return False
        path.unlink()
        logger.info("Backup deleted: %s", filename)
        return True

    def get_backup_path(self, filename: str) -> Path | None:
        path = self._backup_dir() / filename
        if not path.exists() or path.parent.resolve() != self._backup_dir().resolve():
            return None
        return path





    def get_stats(self) -> dict:
        from datetime import datetime, timedelta, timezone
        now_utc = datetime.now(timezone.utc)
        today = now_utc.strftime("%Y-%m-%d")
        days = [(now_utc - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(13, -1, -1)]
        with self._connect() as conn:
            # created_at хранится как ISO-строка UTC, первые 10 символов = дата.
            reg_rows = conn.execute(
                "SELECT substr(created_at, 1, 10) AS d, COUNT(*) FROM users "
                "WHERE created_at >= ? GROUP BY d",
                (days[0],),
            ).fetchall()
            reg_by_day = {r[0]: int(r[1]) for r in reg_rows}
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            portfolios = conn.execute("SELECT COUNT(*) FROM portfolios").fetchone()[0]
            shared = conn.execute(
                "SELECT COUNT(*) FROM portfolios WHERE share_token IS NOT NULL"
            ).fetchone()[0]
            items = conn.execute("SELECT COUNT(*) FROM portfolio_items WHERE deleted_at IS NULL").fetchone()[0]
            active_today = conn.execute(
                "SELECT COUNT(*) FROM users WHERE last_login >= ?", (today,)
            ).fetchone()[0]
            autosync_count = conn.execute(
                "SELECT COUNT(*) FROM portfolio_sync WHERE sync_enabled = 1"
            ).fetchone()[0]
            tg_notif_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE tg_chat_id IS NOT NULL AND coupon_notif_enabled = 1"
            ).fetchone()[0]
        backup_count = len(self.get_backups())
        return {
            "users": int(users),
            "portfolios": int(portfolios),
            "shared_links": int(shared),
            "total_instruments": int(items),
            "active_today": int(active_today),
            "autosync_count": int(autosync_count),
            "tg_notif_count": int(tg_notif_count),
            "backup_count": backup_count,
            "registrations_14d": [{"date": d, "count": reg_by_day.get(d, 0)} for d in days],
        }

    def get_all_portfolios_raw(self) -> list[dict]:
        """Get all portfolios (id, user_id, name) for background jobs."""
        with self._connect() as conn:
            rows = conn.execute("SELECT id, user_id, name FROM portfolios").fetchall()
        return [{"id": r[0], "user_id": r[1], "name": r[2]} for r in rows]

    def get_all_portfolio_items_for_rating(self) -> list[dict]:
        """Return one item per unique ticker (for daily rating refresh).

        Внебиржевые (source='custom') исключены: их «тикер» — произвольная
        подпись пользователя («ТАК СЕБЕ», «Газпром нефть»), она подставляется
        в URL SmartLab. Тот на любой мусорный путь отдаёт HTTP 200 со страницей
        -списком, а не 404, поэтому парсер выуживал оттуда рейтинг и присваивал
        его чужой бумаге — все 8 таких позиций получили "D" (дефолт).

        Фильтр по МИНИМУМУ source в группе, а не по MIN(id): один и тот же
        тикер бывает биржевым у одного пользователя и custom у другого —
        такую группу обходить надо.
        """
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT MIN(id) as id, MIN(portfolio_id) as portfolio_id, ticker, instrument_type
                FROM portfolio_items
                WHERE deleted_at IS NULL
                GROUP BY ticker
                HAVING SUM(CASE WHEN source = 'custom' THEN 0 ELSE 1 END) > 0
                ORDER BY ticker
            """).fetchall()
        return [{"id": r[0], "portfolio_id": r[1], "ticker": r[2], "instrument_type": r[3]} for r in rows]


    # ── User notification settings ─────────────────────────────────────────

    def get_user_notification_settings(self, user_id: int) -> dict:
        """Return coupon notification settings for a user."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT coupon_notif_enabled, coupon_notif_days FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return {"coupon_notif_enabled": False, "coupon_notif_days": 3}
        return {
            "coupon_notif_enabled": bool(row[0]),
            "coupon_notif_days": int(row[1]),
        }

    def update_user_notification_settings(
        self, user_id: int, enabled: bool, days_before: int
    ) -> None:
        """Update coupon notification settings for a user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET coupon_notif_enabled = ?, coupon_notif_days = ? WHERE id = ?",
                (1 if enabled else 0, days_before, user_id),
            )
            conn.commit()

    def get_users_with_coupon_notifications(self) -> list[dict]:
        """Return users who have coupon notifications enabled and a tg_chat_id set."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, username, tg_chat_id, coupon_notif_days
                FROM users
                WHERE coupon_notif_enabled = 1 AND tg_chat_id IS NOT NULL
                """
            ).fetchall()
        return [
            {
                "id": int(row[0]),
                "username": row[1],
                "tg_chat_id": row[2],
                "coupon_notif_days": int(row[3]),
            }
            for row in rows
        ]

    # ── Coupon notifications log ───────────────────────────────────────────

    def mark_coupon_notification_sent(self, item_id: int, coupon_date: str) -> None:
        """Record that a coupon notification was sent for item_id + coupon_date."""
        from datetime import datetime, timezone

        sent_at = datetime.now(timezone.utc).isoformat()
        # Resolve portfolio_id for the item
        with self._connect() as conn:
            row = conn.execute(
                "SELECT portfolio_id FROM portfolio_items WHERE id = ?", (item_id,)
            ).fetchone()
            if not row:
                return
            portfolio_id = row[0]
            conn.execute(
                """
                INSERT OR IGNORE INTO coupon_notifications (portfolio_id, item_id, coupon_date, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (portfolio_id, item_id, coupon_date, sent_at),
            )
            conn.commit()

    def is_coupon_notification_sent(self, item_id: int, coupon_date: str) -> bool:
        """Return True if a notification for this item+coupon_date was already sent."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM coupon_notifications WHERE item_id = ? AND coupon_date = ?",
                (item_id, coupon_date),
            ).fetchone()
        return row is not None

    # ── Price alerts ───────────────────────────────────────────────────────

    def get_price_alerts(self, user_id: int) -> list[dict]:
        """Get all price alerts for a user."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT pa.id, pa.user_id, pa.portfolio_id, pa.item_id, pa.ticker,
                          pa.alert_type, pa.target_price, pa.triggered, pa.created_at, pa.triggered_at
                   FROM price_alerts pa WHERE pa.user_id = ? ORDER BY pa.created_at DESC""",
                (user_id,)
            ).fetchall()
        cols = ["id", "user_id", "portfolio_id", "item_id", "ticker", "alert_type", "target_price", "triggered", "created_at", "triggered_at"]
        return [dict(zip(cols, r)) for r in rows]

    def get_price_alerts_for_item(self, item_id: int, user_id: int) -> list[dict]:
        """Get active price alerts for a specific portfolio item owned by user_id."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM price_alerts WHERE item_id = ? AND user_id = ? AND triggered = 0",
                (item_id, user_id)
            ).fetchall()
        cols = ["id", "user_id", "portfolio_id", "item_id", "ticker", "alert_type", "target_price", "triggered", "created_at", "triggered_at"]
        return [dict(zip(cols, r)) for r in rows]

    def create_price_alert(self, user_id: int, portfolio_id: int, item_id: int, ticker: str, alert_type: str, target_price: float) -> int:
        """Create a new price alert. Returns the new alert id."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO price_alerts (user_id, portfolio_id, item_id, ticker, alert_type, target_price, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, portfolio_id, item_id, ticker, alert_type, target_price, now)
            )
            conn.commit()
            return int(cursor.lastrowid)

    def delete_price_alert(self, alert_id: int, user_id: int) -> bool:
        """Delete a price alert owned by the user. Returns True if deleted."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM price_alerts WHERE id = ? AND user_id = ?",
                (alert_id, user_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    def get_all_active_price_alerts(self) -> list[dict]:
        """Get all non-triggered price alerts with user tg_chat_id."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT pa.id, pa.user_id, pa.item_id, pa.ticker, pa.alert_type, pa.target_price,
                          u.tg_chat_id
                   FROM price_alerts pa
                   JOIN users u ON u.id = pa.user_id
                   WHERE pa.triggered = 0 AND u.tg_chat_id IS NOT NULL"""
            ).fetchall()
        cols = ["id", "user_id", "item_id", "ticker", "alert_type", "target_price", "tg_chat_id"]
        return [dict(zip(cols, r)) for r in rows]

    def mark_price_alert_triggered(self, alert_id: int) -> None:
        """Mark a price alert as triggered with current timestamp."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE price_alerts SET triggered = 1, triggered_at = ? WHERE id = ?",
                (now, alert_id)
            )
            conn.commit()

    def try_mark_notification_sent(self, key: str) -> bool:
        """Atomically claim a one-shot notification key.

        Returns True if this call inserted the key (caller should send),
        False if it was already claimed (another worker or an earlier
        refresh already sent this notification). Prunes keys older than
        30 days to keep the table small."""
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO sent_notifications (key, sent_at) VALUES (?, ?)",
                (key, now.isoformat()),
            )
            conn.execute(
                "DELETE FROM sent_notifications WHERE sent_at < ?",
                ((now - timedelta(days=30)).isoformat(),),
            )
            conn.commit()
            return cursor.rowcount > 0


    # ── Watchlist ───────────────────────────────────────────────────────────

    def get_watchlist(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, user_id, ticker, instrument_type, note, created_at FROM watchlist WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,)
            ).fetchall()
        cols = ["id", "user_id", "ticker", "instrument_type", "note", "created_at"]
        return [dict(zip(cols, r)) for r in rows]

    def add_to_watchlist(self, user_id: int, ticker: str, instrument_type: str, note: str = None) -> int:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT COUNT(*) FROM watchlist WHERE user_id=?", (user_id,)).fetchone()[0] >= 100:
                from app.exceptions import ValidationError
                raise ValidationError("В списке наблюдения максимум 100 бумаг")
            try:
                cursor = conn.execute(
                    "INSERT INTO watchlist (user_id, ticker, instrument_type, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    (user_id, ticker, instrument_type, note, now)
                )
                conn.commit()
                return cursor.lastrowid
            except Exception:
                # Already exists — return existing id
                row = conn.execute(
                    "SELECT id FROM watchlist WHERE user_id = ? AND ticker = ? AND instrument_type = ?",
                    (user_id, ticker, instrument_type)
                ).fetchone()
                return row[0] if row else -1

    def remove_from_watchlist(self, user_id: int, watchlist_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM watchlist WHERE id = ? AND user_id = ?",
                (watchlist_id, user_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    # ── Waitlist ────────────────────────────────────────────

    def add_waitlist_email(self, email: str) -> int:
        """Add email to Pro waitlist. Returns id. Raises IntegrityError on duplicate."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT count(*) FROM waitlist").fetchone()[0] >= 10000:
                raise OverflowError
            cursor = conn.execute(
                "INSERT INTO waitlist (email, created_at) VALUES (?, ?)",
                (email, now),
            )
            conn.commit()
            return int(cursor.lastrowid)  # type: ignore[arg-type]

    # ── Pro payments (YooKassa, for NPD bookkeeping) ─────────────────────────

    def active_payment_ids(self, after: str) -> list[str]:
        with self._connect() as conn:
            return [r[0] for r in conn.execute(
                """SELECT payment_id FROM pro_payments
                   WHERE status='succeeded' AND payment_id>? AND length(payment_id)=36
                   ORDER BY payment_id LIMIT 50""", (after,))]

    def apply_pro_payment(self, payment_id, user_id, plan, amount, days, status, refunded_minor=0, allow_new=True) -> bool:
        """Commit ledger state and paid time together, including out-of-order refunds."""
        from datetime import date, datetime, timedelta, timezone
        today = date.today().isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute("SELECT username,is_pro,pro_until,is_admin FROM users WHERE id=?",
                                (user_id,)).fetchone()
            previous = conn.execute(
                "SELECT user_id,plan,amount,status FROM pro_payments WHERE payment_id=?", (payment_id,)
            ).fetchone()
            if previous:
                if previous[:3] != (user_id, plan, amount):
                    return False
                if previous[3] != "succeeded":
                    return True
            elif not allow_new or (not user and plan != "donation"):
                return False
            username, active, expiry, admin = user or ("", False, None, False)
            inserted = conn.execute(
                """INSERT INTO pro_payments(payment_id,user_id,username,plan,amount,status,created_at)
                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(payment_id) DO NOTHING""",
                (payment_id, user_id, username, plan, amount, status, datetime.now(timezone.utc).isoformat()),
            ).rowcount
            if refunded_minor:
                # Provider returns a cumulative total. A delayed notification cannot undo a refund.
                conn.execute("""UPDATE pro_payments SET refunded_minor=?, review_required=?
                                WHERE payment_id=? AND refunded_minor<?""",
                             (refunded_minor, int(plan != "donation" and status == "succeeded"),
                              payment_id, refunded_minor))
            if status == "succeeded":
                if plan == "donation" or not inserted or admin or (active and expiry is None):
                    return True
                base = max(today, expiry[:10]) if active and expiry else today
                end = (date.fromisoformat(base) + timedelta(days=days)).isoformat()
                start = (date.fromisoformat(base) + timedelta(days=1)).isoformat() if active and expiry and expiry >= today else today
                conn.execute("INSERT INTO pro_grants VALUES(?,?,?,?)", (payment_id, user_id, start, end))
                conn.execute("UPDATE users SET is_pro=1, pro_until=? WHERE id=?", (end, user_id))
                return True

            if inserted or not conn.execute(
                """UPDATE pro_payments SET status=? WHERE payment_id=? AND user_id=? AND plan=?
                   AND status='succeeded'""", (status, payment_id, user_id, plan)
            ).rowcount:
                return True
            if plan == "donation":
                return True
            grant = conn.execute("SELECT start_on,end_on FROM pro_grants WHERE payment_id=? AND user_id=?",
                                 (payment_id, user_id)).fetchone()
            conn.execute("UPDATE pro_payments SET review_required=? WHERE payment_id=?",
                         (int(not grant), payment_id))
            if not grant:
                logger.warning("AUDIT refund without attributable paid period user_id=%d", user_id)
                return True
            start, end = grant
            latest = conn.execute("SELECT MAX(end_on) FROM pro_grants WHERE user_id=?", (user_id,)).fetchone()[0]
            conn.execute("DELETE FROM pro_grants WHERE payment_id=?", (payment_id,))
            if admin or not active or expiry != latest or end < today:
                return True
            # Keep later purchases intact, moving them up by the unused portion only.
            shift = (date.fromisoformat(max(today, start)) - date.fromisoformat(end)).days - 1
            offset = f"{shift} days"
            conn.execute("""UPDATE pro_grants SET start_on=date(start_on,?), end_on=date(end_on,?)
                            WHERE user_id=? AND start_on>=?""", (offset, offset, user_id, end))
            until = (date.fromisoformat(expiry) + timedelta(days=shift)).isoformat()
            if until < today:
                conn.execute("UPDATE users SET is_pro=0, pro_until=NULL WHERE id=?", (user_id,))
            else:
                conn.execute("UPDATE users SET pro_until=? WHERE id=?", (until, user_id))
            return True

    def record_pro_payment(self, payment_id: str, user_id: int, username: str,
                           plan: str, amount: float, status: str) -> bool:
        """Записать платёж по id ЮKassa; False — такой платёж уже записан.

        Атомарная «заявка» на платёж: повторное уведомление о том же платеже
        не должно продлевать Pro ещё раз (аудит 12.10.2026, LOW).
        """
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO pro_payments (payment_id, user_id, username, plan, amount, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(payment_id) DO NOTHING""",
                (payment_id, user_id, username, plan, amount, status, now),
            )
            conn.commit()
            return cursor.rowcount == 1

    def delete_pro_payment(self, payment_id: str) -> None:
        """Снять заявку на платёж (Pro не удалось выдать — повтор уведомления должен пройти)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM pro_payments WHERE payment_id = ?", (payment_id,))
            conn.commit()

    # ── Support tickets ─────────────────────────────────────────────────────

    def create_support_ticket(self, user_id: int, message: str) -> int:
        from datetime import datetime, timezone
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO support_tickets (user_id, message, created_at) VALUES (?, ?, ?)",
                (user_id, message, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            ticket_id = cur.lastrowid
        logger.info("AUDIT support_ticket_created: id=%s user_id=%d", ticket_id, user_id)
        return int(ticket_id)

    def list_support_tickets(self, status: str | None = None, limit: int = 200) -> list[dict]:
        where, args = ("WHERE t.status = ?", [status]) if status else ("", [])
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT t.id, t.user_id, u.username, u.email, u.tg_chat_id, t.message,
                           t.status, t.created_at, t.handled_at
                    FROM support_tickets t LEFT JOIN users u ON u.id = t.user_id
                    {where} ORDER BY t.created_at DESC, t.id DESC LIMIT ?""",
                (*args, limit),
            ).fetchall()
        replies = self.list_support_replies([r[0] for r in rows])
        return [
            {"id": r[0], "user_id": r[1], "username": r[2], "email": r[3],
             "has_telegram": bool(r[4]), "message": r[5], "status": r[6],
             "created_at": r[7], "handled_at": r[8], "replies": replies.get(r[0], [])}
            for r in rows
        ]

    def count_open_support_tickets(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM support_tickets WHERE status = 'open'"
            ).fetchone()[0]

    def set_support_ticket_done(self, ticket_id: int, done: bool) -> bool:
        from datetime import datetime, timezone
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE support_tickets SET status = ?, handled_at = ? WHERE id = ?",
                ("done" if done else "open",
                 datetime.now(timezone.utc).isoformat() if done else None, ticket_id),
            )
            conn.commit()
            changed = cur.rowcount > 0
        if changed:
            logger.info("AUDIT support_ticket_%s: id=%d", "done" if done else "reopened", ticket_id)
        return changed

    def get_support_ticket_user_id(self, ticket_id: int) -> int | None:
        with self._connect() as conn:
            row = conn.execute("SELECT user_id FROM support_tickets WHERE id = ?", (ticket_id,)).fetchone()
        return row[0] if row else None

    def add_support_reply(self, ticket_id: int, body: str) -> bool:
        """Ответ админа на обращение; False — обращения нет."""
        from datetime import datetime, timezone
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM support_tickets WHERE id = ?", (ticket_id,)).fetchone() is None:
                return False
            conn.execute(
                "INSERT INTO support_replies (ticket_id, body, created_at) VALUES (?, ?, ?)",
                (ticket_id, body, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        logger.info("AUDIT support_reply_added: ticket_id=%d", ticket_id)
        return True

    def list_support_replies(self, ticket_ids: list[int]) -> dict[int, list[dict]]:
        if not ticket_ids:
            return {}
        marks = ",".join("?" * len(ticket_ids))
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT ticket_id, body, created_at, read_at FROM support_replies
                    WHERE ticket_id IN ({marks}) ORDER BY created_at, id""",
                ticket_ids,
            ).fetchall()
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(r[0], []).append(
                {"body": r[1], "created_at": r[2], "is_read": r[3] is not None}
            )
        return out

    def list_user_support_tickets(self, user_id: int, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, message, status, created_at FROM support_tickets
                   WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT ?""",
                (user_id, limit),
            ).fetchall()
        tickets = [{"id": r[0], "message": r[1], "status": r[2], "created_at": r[3]} for r in rows]
        replies = self.list_support_replies([t["id"] for t in tickets])
        for t in tickets:
            t["replies"] = replies.get(t["id"], [])
        return tickets

    def count_unread_support_replies(self, user_id: int) -> int:
        with self._connect() as conn:
            return conn.execute(
                """SELECT COUNT(*) FROM support_replies r
                   JOIN support_tickets t ON t.id = r.ticket_id
                   WHERE t.user_id = ? AND r.read_at IS NULL""",
                (user_id,),
            ).fetchone()[0]

    def mark_support_replies_read(self, user_id: int) -> None:
        from datetime import datetime, timezone
        with self._connect() as conn:
            conn.execute(
                """UPDATE support_replies SET read_at = ?
                   WHERE read_at IS NULL AND ticket_id IN
                         (SELECT id FROM support_tickets WHERE user_id = ?)""",
                (datetime.now(timezone.utc).isoformat(), user_id),
            )
            conn.commit()

    def get_pro_payments(self, limit: int = 200) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT payment_id, user_id, username, plan, amount, status, receipt_done, created_at,
                          refunded_minor, review_required
                   FROM pro_payments ORDER BY review_required DESC, created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [
            {"payment_id": r[0], "user_id": r[1], "username": r[2], "plan": r[3],
             "amount": r[4], "status": r[5], "receipt_done": bool(r[6]), "created_at": r[7],
             "refunded": r[8] / 100, "review_required": bool(r[9]),
             "net": round(r[4] - r[8] / 100, 2) if r[5] == "succeeded" else 0}
            for r in rows
        ]

    def get_revenue_by_day(self, days: int = 30) -> dict:
        """Daily succeeded-payment revenue for the last `days` days (admin chart).

        Groups by the UTC date in created_at (ISO string); the window is anchored
        to the current UTC date, never the host local date. Returns rows for every
        day in the window (zero-filled), oldest first, plus a period total.
        """
        from datetime import datetime, timedelta, timezone
        days = max(1, min(int(days), 365))
        today = datetime.now(timezone.utc).date()
        start = (today - timedelta(days=days - 1)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT substr(created_at, 1, 10) AS d,
                          SUM(CAST(round(amount*100) AS INTEGER) - refunded_minor) / 100.0 AS total,
                          COUNT(*) AS cnt
                   FROM pro_payments
                   WHERE status = 'succeeded' AND substr(created_at, 1, 10) >= ?
                   GROUP BY d""",
                (start,),
            ).fetchall()
        by_day = {r[0]: (float(r[1] or 0), int(r[2])) for r in rows}
        series = []
        total_sum = 0.0
        total_cnt = 0
        for i in range(days):
            d = (today - timedelta(days=days - 1 - i)).isoformat()
            amount, cnt = by_day.get(d, (0.0, 0))
            total_sum += amount
            total_cnt += cnt
            series.append({"date": d, "amount": amount, "count": cnt})
        return {"days": days, "series": series, "total": round(total_sum, 2), "count": total_cnt}

    def set_payment_receipt_done(self, payment_id: str, done: bool) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE pro_payments SET receipt_done = ? WHERE payment_id = ?",
                (1 if done else 0, payment_id),
            )
            conn.commit()
            return int(cur.rowcount)

    # ── T-Bank auto-sync ─────────────────────────────────────────────────────

    def get_tbank_items(self, portfolio_id: int) -> list[dict]:
        """Return portfolio_items with source='tbank' that are not soft-deleted."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, ticker, instrument_type, quantity, purchase_price, figi
                FROM portfolio_items
                WHERE portfolio_id = ? AND source = 'tbank' AND deleted_at IS NULL
                ORDER BY id ASC
                """,
                (portfolio_id,),
            ).fetchall()
        return [
            {
                "id": int(row[0]),
                "ticker": row[1],
                "instrument_type": row[2],
                "quantity": float(row[3]),
                "purchase_price": float(row[4]),
                "figi": row[5],
            }
            for row in rows
        ]

    def upsert_sync_config(
        self,
        portfolio_id: int,
        tbank_token_enc: str,
        tbank_token_prefix: str,
        tbank_account_id: str,
        bonds_only: bool,
    ) -> None:
        self.assert_legacy_position_write(portfolio_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO portfolio_sync
                    (portfolio_id, tbank_token_enc, tbank_token_prefix, tbank_account_id, bonds_only, sync_enabled)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(portfolio_id) DO UPDATE SET
                    tbank_token_enc = excluded.tbank_token_enc,
                    tbank_token_prefix = excluded.tbank_token_prefix,
                    tbank_account_id = excluded.tbank_account_id,
                    bonds_only = excluded.bonds_only,
                    sync_enabled = 1
                """,
                (portfolio_id, tbank_token_enc, tbank_token_prefix, tbank_account_id, int(bonds_only)),
            )
            conn.commit()

    def get_sync_config(self, portfolio_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, portfolio_id, tbank_token_enc, tbank_token_prefix,
                       tbank_account_id, bonds_only, sync_enabled, last_sync_at, last_sync_error,
                       cash_balance, cash_updated_at, last_operations_sync_at
                FROM portfolio_sync
                WHERE portfolio_id = ?
                """,
                (portfolio_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "portfolio_id": row[1],
            "tbank_token_enc": row[2],
            "tbank_token_prefix": row[3],
            "tbank_account_id": row[4],
            "bonds_only": bool(row[5]),
            "sync_enabled": bool(row[6]),
            "last_sync_at": row[7],
            "last_sync_error": row[8],
            "cash_balance": row[9],
            "cash_updated_at": row[10],
            "last_operations_sync_at": row[11],
        }

    def update_sync_cash(self, portfolio_id: int, cash_json: str) -> None:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE portfolio_sync SET cash_balance = ?, cash_updated_at = ? WHERE portfolio_id = ?",
                (cash_json, now, portfolio_id),
            )
            conn.commit()

    def update_operations_sync_at(self, portfolio_id: int, ts: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE portfolio_sync SET last_operations_sync_at = ? WHERE portfolio_id = ?",
                (ts, portfolio_id),
            )
            conn.commit()

    def update_sync_token(self, portfolio_id: int, tbank_token_enc: str) -> None:
        """Persist a re-encrypted broker token (lazy migration to the active key)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE portfolio_sync SET tbank_token_enc = ? WHERE portfolio_id = ?",
                (tbank_token_enc, portfolio_id),
            )
            conn.commit()

    def acquire_sync_lock(
        self, portfolio_id: int, now_ts: int, ttl_seconds: int
    ) -> bool:
        """Cross-process advisory lock for a portfolio sync (sync_locks table).

        Returns True if the lock was acquired (no live lock held), False if
        another worker still holds it within the TTL. A stale lock (older than
        ``ttl_seconds`` — e.g. a crashed worker that never released) is reclaimed.

        Atomic via an upsert guarded by the staleness check in its WHERE clause:
        the row is written only when absent or expired, and rowcount tells us
        whether we won.
        """
        cutoff = now_ts - ttl_seconds
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_locks (portfolio_id, acquired_at)
                VALUES (?, ?)
                ON CONFLICT(portfolio_id) DO UPDATE SET acquired_at = excluded.acquired_at
                WHERE sync_locks.acquired_at < ?
                """,
                (portfolio_id, now_ts, cutoff),
            )
            conn.commit()
            return cur.rowcount > 0

    def release_sync_lock(self, portfolio_id: int) -> None:
        """Release a previously acquired sync lock."""
        with self._connect() as conn:
            conn.execute("DELETE FROM sync_locks WHERE portfolio_id = ?", (portfolio_id,))
            conn.commit()

    def upsert_tbank_coupons(
        self,
        portfolio_id: int,
        figi: str,
        coupons_total: float,
        first_buy_date: str | None,
    ) -> None:
        """Store aggregated realized coupons (RUB) per T-Bank position (by figi)."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tbank_coupons
                    (portfolio_id, figi, coupons_total, first_buy_date, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(portfolio_id, figi) DO UPDATE SET
                    coupons_total = excluded.coupons_total,
                    first_buy_date = COALESCE(excluded.first_buy_date, tbank_coupons.first_buy_date),
                    updated_at = excluded.updated_at
                """,
                (portfolio_id, figi, float(coupons_total), first_buy_date, now),
            )
            conn.commit()

    def get_tbank_coupons(self, portfolio_id: int) -> dict[str, dict]:
        """Return {figi: {coupons_total, first_buy_date}} for a portfolio."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT figi, coupons_total, first_buy_date FROM tbank_coupons WHERE portfolio_id = ?",
                (portfolio_id,),
            ).fetchall()
        return {
            row[0]: {"coupons_total": float(row[1]), "first_buy_date": row[2]}
            for row in rows
        }

    def delete_tbank_coupons(self, portfolio_id: int, figi: str) -> int:
        """Drop the realized-coupon record for a figi (e.g. position fully sold)."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM tbank_coupons WHERE portfolio_id = ? AND figi = ?",
                (portfolio_id, figi),
            )
            conn.commit()
            return int(cur.rowcount)

    def set_sync_enabled(self, portfolio_id: int, enabled: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE portfolio_sync SET sync_enabled = ? WHERE portfolio_id = ?",
                (int(enabled), portfolio_id),
            )
            conn.commit()

    def update_sync_status(
        self,
        portfolio_id: int,
        last_sync_at: str,
        last_sync_error: str | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE portfolio_sync
                SET last_sync_at = ?, last_sync_error = ?
                WHERE portfolio_id = ?
                """,
                (last_sync_at, last_sync_error, portfolio_id),
            )
            conn.commit()

    def get_all_enabled_syncs(self) -> list[dict]:
        """Return all sync configs where sync_enabled=1, with user_id from portfolios."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ps.id, ps.portfolio_id, ps.tbank_token_enc, ps.tbank_token_prefix,
                       ps.tbank_account_id, ps.bonds_only, ps.sync_enabled,
                       ps.last_sync_at, ps.last_sync_error,
                       p.user_id
                FROM portfolio_sync ps
                JOIN portfolios p ON p.id = ps.portfolio_id
                WHERE ps.sync_enabled = 1
                """,
            ).fetchall()
        return [
            {
                "id": row[0],
                "portfolio_id": row[1],
                "tbank_token_enc": row[2],
                "tbank_token_prefix": row[3],
                "tbank_account_id": row[4],
                "bonds_only": bool(row[5]),
                "sync_enabled": bool(row[6]),
                "last_sync_at": row[7],
                "last_sync_error": row[8],
                "user_id": row[9],
            }
            for row in rows
        ]

    @staticmethod
    def insert_redemption(conn, pid, account, record):
        """Only attach a result to an inactive position on its original account."""
        refs = json.loads(record["aliases"])
        for key in refs:
            if conn.execute("""SELECT 1 FROM portfolio_items WHERE portfolio_id=? AND source='tbank'
                               AND deleted_at IS NULL AND (ticker=? OR figi=?)""",
                            (pid, record["ticker"], key)).fetchone():
                raise ValueError("Active position")
        conn.execute("""INSERT INTO tbank_redemptions
                     (portfolio_id,account_id,figi,ticker,operation_id,redeemed_at,cost_minor,fee_minor,
                      principal_minor,sale_minor,isin,name,aliases)
                     VALUES (:pid,:account,:figi,:ticker,:operation_id,:redeemed_at,:cost_minor,:fee_minor,
                             :principal_minor,:sale_minor,:isin,:name,:aliases)""",
                     dict(record, pid=pid, account=account))

    def record_historical_redemptions(self, cfg, records):
        pid, account = cfg["portfolio_id"], cfg["tbank_account_id"]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("""SELECT 1 FROM portfolio_sync WHERE portfolio_id=? AND tbank_account_id=?
                                   AND sync_enabled=1 AND last_sync_at IS ?""",
                                (pid, account, cfg["last_sync_at"])).fetchone():
                raise ValueError("Sync changed")
            for record in records:
                self.insert_redemption(conn, pid, account, record)

    def redeemed_tickers(self, pid, account):
        with self._connect() as conn:
            return {r[0] for r in conn.execute(
                "SELECT ticker FROM tbank_redemptions WHERE portfolio_id=? AND account_id=?", (pid, account))}

    def sales_since(self, pid, account):
        with self._connect() as conn:
            row = conn.execute("SELECT since FROM tbank_sales WHERE portfolio_id=? AND account_id=?",
                               (pid, account)).fetchone()
        return row[0] if row else None

    def record_sales(self, cfg, since, operations, positions, *, transaction=None, pending=()):
        from contextlib import nullcontext
        from app.services.tbank_sales import sale_history
        pid, account = cfg["portfolio_id"], cfg["tbank_account_id"]
        ids = sorted(o["id"] for o in operations if o.get("instrumentType") in ("bond", "share", "etf")
                     and o["operation_type"].removeprefix("OPERATION_TYPE_") in
                     ("BUY", "BUY_CARD", "SELL", "SELL_CARD", "BROKER_FEE", "BOND_REPAYMENT", "BOND_REPAYMENT_FULL"))
        with (self._connect() if transaction is None else nullcontext(transaction)) as conn:
            if transaction is None:
                conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("""SELECT 1 FROM portfolio_sync WHERE portfolio_id=? AND tbank_account_id=?
                                   AND sync_enabled=1 AND last_sync_at IS ?""",
                                (pid, account, cfg["last_sync_at"])).fetchone():
                raise ValueError("Sync changed")
            previous = conn.execute("SELECT movement_ids, items FROM tbank_sales WHERE portfolio_id=? AND account_id=?",
                                    (pid, account)).fetchone()
            if previous:
                prior_ids = set(json.loads(previous[0]))
                if set(ids) < prior_ids and not any(o["operation_type"] in
                        ("OPERATION_TYPE_SELL", "OPERATION_TYPE_SELL_CARD", "OPERATION_TYPE_BOND_REPAYMENT_FULL")
                        for o in operations):
                    # A coupon-only delta cannot replace the prior sales snapshot.
                    return
                if not prior_ids.issubset(ids):
                    raise ValueError("Incomplete sales journal")
            redeemed = {r[0] for r in conn.execute(
                "SELECT ticker FROM tbank_redemptions WHERE portfolio_id=? AND account_id=?", (pid, account))}
            reports = {uid: json.loads(data) for uid, data in conn.execute(
                "SELECT asset_uid, evidence FROM tbank_sale_reports WHERE portfolio_id=? AND account_id=?",
                (pid, account))}
            items = sale_history(operations, positions, redeemed, pending=pending, reports=reports)
            if pending and previous:
                # Keep the last confirmed projection for unresolved tickers, not their apparent exits.
                items.extend(i for i in json.loads(previous[1]) if i["ticker"].upper() in pending)
                items.sort(key=lambda i: i["date"], reverse=True)
            conn.execute("""INSERT INTO tbank_sales VALUES (?,?,?,?,?)
                         ON CONFLICT(portfolio_id,account_id) DO UPDATE SET
                         movement_ids=excluded.movement_ids, items=excluded.items
                         WHERE items<>excluded.items OR movement_ids<>excluded.movement_ids""",
                         (pid, account, since, json.dumps(ids), json.dumps(items, ensure_ascii=False)))

    def sales_history(self, pid):
        with self._connect() as conn:
            row = conn.execute("""SELECT r.items,s.bonds_only FROM tbank_sales r JOIN portfolio_sync s
                ON r.portfolio_id=s.portfolio_id AND r.account_id=s.tbank_account_id
                WHERE r.portfolio_id=?""", (pid,)).fetchone()
        items = json.loads(row[0]) if row else []
        for item in items:
            item["included"] = (not item["warning"] and item["currency"] == "rub"
                                and (not row[1] or item["type"] == "bond"))
        return items

    def sales_profit(self, pid):
        return sum(round(i["profit"] * 100) for i in self.sales_history(pid) if i["included"]) / 100

    def redemption_history(self, pid):
        with self._connect() as conn:
            conn.execute("BEGIN")
            coupons = dict(conn.execute("""SELECT e.figi, SUM(e.amount_minor) FROM tbank_coupon_events e
                JOIN portfolio_sync s ON s.portfolio_id=e.portfolio_id AND s.tbank_account_id=e.account_id
                WHERE e.portfolio_id=? AND e.currency='rub' GROUP BY e.figi""", (pid,)))
            rows = conn.execute("""SELECT r.figi,r.ticker,r.isin,r.name,r.redeemed_at,r.principal_minor,
                    r.cost_minor,r.fee_minor,r.sale_minor,r.aliases FROM tbank_redemptions r JOIN portfolio_sync s
                    ON s.portfolio_id=r.portfolio_id AND s.tbank_account_id=r.account_id
                    WHERE r.portfolio_id=? AND NOT EXISTS (SELECT 1 FROM portfolio_items i
                        WHERE i.portfolio_id=r.portfolio_id AND i.figi=r.figi AND i.source='tbank'
                        AND i.deleted_at IS NULL) ORDER BY r.redeemed_at DESC""", (pid,)).fetchall()
        result = []
        for figi, ticker, isin, name, date, principal, cost, fee, sales, aliases in rows:
            received = sum(coupons.get(key, 0) for key in (json.loads(aliases) if aliases else [figi]))
            capital = principal + sales - cost - fee
            result.append(dict(ticker=ticker, isin=isin or ticker, name=name or ticker, date=date,
                               principal=principal / 100, sales=sales / 100, cost=cost / 100,
                               fees=fee / 100, coupons=received / 100, capital=capital / 100,
                               profit=(capital + received) / 100))
        return result

    def redemption_profit(self, portfolio_id: int) -> float:
        """Coupons are reported independently by closed_coupon_total."""
        with self._connect() as conn:
            minor = conn.execute("""
                SELECT COALESCE(SUM(r.principal_minor+r.sale_minor-r.cost_minor-r.fee_minor),0)
                FROM tbank_redemptions r JOIN portfolio_sync s
                  ON s.portfolio_id=r.portfolio_id AND s.tbank_account_id=r.account_id
                WHERE r.portfolio_id=? AND NOT EXISTS (
                    SELECT 1 FROM portfolio_items i WHERE i.portfolio_id=r.portfolio_id
                    AND i.figi=r.figi AND i.source='tbank' AND i.deleted_at IS NULL)
            """, (portfolio_id,)).fetchone()[0]
            return minor / 100

    def close_tbank_items(
        self, cfg: dict, items: list[dict], *, resolve: bool = False, remaining_error: str | None = None,
        redemptions: dict | None = None, partial: dict | None = None,
    ) -> int:
        """Soft-close an unchanged batch atomically. Coupon history belongs to the account."""
        from datetime import datetime, timezone

        pid = cfg["portfolio_id"]
        self.assert_legacy_position_write(pid)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT 1 FROM portfolio_sync
                   WHERE portfolio_id=? AND tbank_account_id=? AND sync_enabled=1 AND bonds_only=?
                     AND last_sync_at IS ? AND last_sync_error IS ?""",
                (pid, cfg["tbank_account_id"], cfg["bonds_only"], cfg["last_sync_at"], cfg["last_sync_error"]),
            ).fetchone()
            if not current or (resolve and conn.execute(
                "SELECT 1 FROM sync_locks WHERE portfolio_id=?", (pid,),
            ).fetchone()):
                raise ValueError("Состояние сверки изменилось")
            for item in items:
                changed = conn.execute(
                    """UPDATE portfolio_items SET deleted_at=?
                       WHERE id=? AND portfolio_id=? AND source='tbank' AND deleted_at IS NULL
                         AND ticker=? AND instrument_type=? AND figi IS ? AND quantity=? AND purchase_price=?""",
                    (now, item["id"], pid, item["ticker"], item["instrument_type"],
                     item["figi"], item["quantity"], item["purchase_price"]),
                )
                if changed.rowcount != 1:
                    raise ValueError("Позиция изменилась во время сверки")
                if redemptions and item["figi"] in redemptions:
                    self.insert_redemption(conn, pid, cfg["tbank_account_id"], redemptions[item["figi"]])
            if partial:
                # A failed projection must roll back the soft-close too.
                self.record_sales(cfg, partial["since"], partial["operations"], partial["positions"],
                                  transaction=conn, pending=partial["pending"])
                conn.execute("UPDATE portfolio_sync SET cash_balance=?, cash_updated_at=? WHERE portfolio_id=?",
                             (json.dumps(partial["cash"], ensure_ascii=False), now, pid))
            if resolve:
                conn.execute("UPDATE portfolio_sync SET last_sync_error=? WHERE portfolio_id=?",
                             (remaining_error, pid))
        return len(items)

    # ── Benchmark snapshots ─────────────────────────────────────────
    def upsert_benchmark_snapshot(self, benchmark: str, snapshot_date: str, value: float) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO benchmark_snapshots (benchmark, snapshot_date, value) "
                "VALUES (?, ?, ?)",
                (benchmark.upper(), snapshot_date, float(value)),
            )
            conn.commit()

    def bulk_upsert_benchmark_snapshots(self, benchmark: str, rows: list[dict]) -> int:
        if not rows:
            return 0
        bm = benchmark.upper()
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO benchmark_snapshots (benchmark, snapshot_date, value) "
                "VALUES (?, ?, ?)",
                [(bm, r["date"], float(r["value"])) for r in rows if r.get("date") and r.get("value") is not None],
            )
            conn.commit()
        return len(rows)

    def get_benchmark_snapshots(self, benchmark: str, days: int) -> list[dict]:
        from datetime import date, timedelta
        date_from = (date.today() - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                "SELECT snapshot_date, value FROM benchmark_snapshots "
                "WHERE benchmark = ? AND snapshot_date >= ? ORDER BY snapshot_date ASC",
                (benchmark.upper(), date_from),
            )
            return [{"date": r[0], "value": r[1]} for r in cursor.fetchall()]


storage_service = StorageService()
