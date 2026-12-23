"""
Tests for storage service.
"""

import pytest

from app.services.storage_service import StorageService

# Bootstrap always creates admin user + portfolio with id=1
TEST_PORTFOLIO_ID = 1


class TestStorageService:
    """Tests for StorageService CRUD operations."""

    @pytest.fixture
    def service(self, settings_override) -> StorageService:
        return StorageService()

    def test_add_item(self, service: StorageService) -> None:
        """Test adding an item to storage."""
        item_id = service.add_item(
            ticker="TEST",
            instrument_type="stock",
            quantity=100,
            purchase_price=250.0,
            portfolio_id=TEST_PORTFOLIO_ID,
        )

        assert item_id > 0

    def test_get_items_empty(self, service: StorageService) -> None:
        """Test getting items from empty storage."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        items = service.get_items(TEST_PORTFOLIO_ID)

        assert items == []

    def test_get_items_after_add(self, service: StorageService) -> None:
        """Test getting items after adding."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        item_id = service.add_item(
            ticker="TEST",
            instrument_type="stock",
            quantity=100,
            purchase_price=250.0,
            portfolio_id=TEST_PORTFOLIO_ID,
        )

        items = service.get_items(TEST_PORTFOLIO_ID)

        assert len(items) == 1
        assert items[0]["id"] == item_id
        assert items[0]["ticker"] == "TEST"
        assert items[0]["instrument_type"] == "stock"
        assert items[0]["quantity"] == 100.0
        assert items[0]["purchase_price"] == 250.0
        assert items[0]["manual_coupon"] is None

    def test_delete_item(self, service: StorageService) -> None:
        """Test deleting an item."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        item_id = service.add_item(
            ticker="TEST",
            instrument_type="stock",
            quantity=100,
            purchase_price=250.0,
            portfolio_id=TEST_PORTFOLIO_ID,
        )

        deleted = service.delete_item(item_id, TEST_PORTFOLIO_ID)

        assert deleted == 1
        assert service.get_items(TEST_PORTFOLIO_ID) == []

    def test_delete_nonexistent_item(self, service: StorageService) -> None:
        """Test deleting a nonexistent item."""
        deleted = service.delete_item(9999, TEST_PORTFOLIO_ID)

        assert deleted == 0

    def test_update_item(self, service: StorageService) -> None:
        """Test updating an item."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        item_id = service.add_item(
            ticker="TEST",
            instrument_type="stock",
            quantity=100,
            purchase_price=250.0,
            portfolio_id=TEST_PORTFOLIO_ID,
        )

        updated = service.update_item(
            item_id=item_id,
            portfolio_id=TEST_PORTFOLIO_ID,
            quantity=150,
            purchase_price=260.0,
        )

        assert updated == 1
        items = service.get_items(TEST_PORTFOLIO_ID)
        assert items[0]["quantity"] == 150.0
        assert items[0]["purchase_price"] == 260.0

    def test_update_nonexistent_item(self, service: StorageService) -> None:
        """Test updating a nonexistent item."""
        updated = service.update_item(
            item_id=9999,
            portfolio_id=TEST_PORTFOLIO_ID,
            quantity=150,
            purchase_price=260.0,
        )

        assert updated == 0

    def test_update_coupon(self, service: StorageService) -> None:
        """Test updating coupon for a bond."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        item_id = service.add_item(
            ticker="TESTBOND",
            instrument_type="bond",
            quantity=10,
            purchase_price=920.0,
            portfolio_id=TEST_PORTFOLIO_ID,
        )

        updated = service.update_coupon(item_id=item_id, portfolio_id=TEST_PORTFOLIO_ID, coupon=15.5)

        assert updated == 1
        items = service.get_items(TEST_PORTFOLIO_ID)
        assert items[0]["manual_coupon"] == 15.5

    def test_update_coupon_nonexistent(self, service: StorageService) -> None:
        """Test updating coupon for nonexistent item."""
        updated = service.update_coupon(item_id=9999, portfolio_id=TEST_PORTFOLIO_ID, coupon=15.5)

        assert updated == 0

    def test_delete_multiple_items(self, service: StorageService) -> None:
        """Test deleting multiple items."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        id1 = service.add_item("SBER", "stock", 100, 250.0, TEST_PORTFOLIO_ID)
        id2 = service.add_item("GAZP", "stock", 50, 150.0, TEST_PORTFOLIO_ID)
        id3 = service.add_item("TATN", "stock", 30, 300.0, TEST_PORTFOLIO_ID)

        deleted = service.delete_items([id1, id3], TEST_PORTFOLIO_ID)

        assert deleted == 2
        items = service.get_items(TEST_PORTFOLIO_ID)
        assert len(items) == 1
        assert items[0]["id"] == id2

    def test_delete_empty_list(self, service: StorageService) -> None:
        """Test deleting empty list of items."""
        deleted = service.delete_items([], TEST_PORTFOLIO_ID)

        assert deleted == 0

    def test_add_bond_item(self, service: StorageService) -> None:
        """Test adding a bond item."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        item_id = service.add_item(
            ticker="TESTBOND",
            instrument_type="bond",
            quantity=10,
            purchase_price=920.0,
            portfolio_id=TEST_PORTFOLIO_ID,
        )

        assert item_id > 0
        items = service.get_items(TEST_PORTFOLIO_ID)
        assert items[0]["instrument_type"] == "bond"

    def test_items_ordered_by_id(self, service: StorageService) -> None:
        """Test that items are returned ordered by ID."""
        with service._connect() as conn:
            conn.execute("DELETE FROM portfolio_items WHERE portfolio_id = ?", (TEST_PORTFOLIO_ID,))
            conn.commit()

        id1 = service.add_item("SBER", "stock", 100, 250.0, TEST_PORTFOLIO_ID)
        id2 = service.add_item("GAZP", "stock", 50, 150.0, TEST_PORTFOLIO_ID)
        id3 = service.add_item("TATN", "stock", 30, 300.0, TEST_PORTFOLIO_ID)

        items = service.get_items(TEST_PORTFOLIO_ID)

        assert [item["id"] for item in items] == [id1, id2, id3]


class TestSnapshotGuard:
    """Daily-snapshot guard against MOEX-outage zeros (false dip on charts)."""

    @pytest.fixture
    def service(self, settings_override) -> StorageService:
        return StorageService()

    def _fresh_portfolio(self, service: StorageService) -> int:
        # Isolated portfolio with no pre-existing snapshots, so the guard's
        # effect on today's row is unambiguous.
        return service.create_portfolio(user_id=1, name="snap-guard-test")

    def test_skips_zero_value_with_cost(self, service: StorageService) -> None:
        # Simulates MOEX outage: prices never loaded → value 0 while cost > 0.
        from datetime import date
        today = date.today().isoformat()
        pid = self._fresh_portfolio(service)
        service.save_portfolio_snapshot(pid, total_value=0.0, total_cost=100000.0)
        snaps = service.get_portfolio_snapshots(pid)
        # No snapshot must be written for today (the outage zero was skipped).
        assert not any(s["date"] == today for s in snaps)

    def test_writes_real_snapshot(self, service: StorageService) -> None:
        from datetime import date
        today = date.today().isoformat()
        pid = self._fresh_portfolio(service)
        service.save_portfolio_snapshot(pid, total_value=105000.0, total_cost=100000.0)
        snaps = service.get_portfolio_snapshots(pid)
        assert any(s["date"] == today and s["total_value"] == 105000.0 for s in snaps)

    def test_allows_zero_cost_empty_portfolio(self, service: StorageService) -> None:
        # Empty portfolio (cost 0) is a legitimate zero, not an outage — must write.
        from datetime import date
        today = date.today().isoformat()
        pid = self._fresh_portfolio(service)
        service.save_portfolio_snapshot(pid, total_value=0.0, total_cost=0.0)
        snaps = service.get_portfolio_snapshots(pid)
        assert any(s["date"] == today for s in snaps)


class TestRateLimits:
    """Rate-limit windows expire independently of callers using other durations."""

    def test_short_window_preserves_active_long_windows(
        self, storage_service: StorageService, monkeypatch
    ) -> None:
        import time

        now = [7_200]
        monkeypatch.setattr(time, "time", lambda: now[0])
        keys = {
            seconds: f"cross-window-test:{seconds}"
            for seconds in (60, 300, 900, 3600)
        }

        with storage_service._connect() as conn:
            conn.execute("DELETE FROM rate_limits WHERE key LIKE 'cross-window-test:%'")
            conn.commit()

        for seconds, key in keys.items():
            assert storage_service.check_rate_limit(key, seconds, 1)
            assert storage_service.is_rate_limited(key, seconds, 1)

        now[0] += 121
        assert storage_service.check_rate_limit("cross-window-test:trigger", 60, 1)

        assert not storage_service.is_rate_limited(keys[60], 60, 1)
        for seconds in (300, 900, 3600):
            assert storage_service.is_rate_limited(keys[seconds], seconds, 1)

    def test_new_short_window_keeps_normal_limit_behavior(
        self, storage_service: StorageService, monkeypatch
    ) -> None:
        import time

        monkeypatch.setattr(time, "time", lambda: 7_321)
        key = "cross-window-test:ordinary"
        with storage_service._connect() as conn:
            conn.execute("DELETE FROM rate_limits WHERE key = ?", (key,))
            conn.commit()

        assert storage_service.check_rate_limit(key, 60, 1)
        assert not storage_service.check_rate_limit(key, 60, 1)

        with storage_service._connect() as conn:
            row = conn.execute(
                "SELECT window_start, expires_at, count FROM rate_limits WHERE key = ?",
                (key,),
            ).fetchone()
        assert row == (7_320, 7_380, 1)


class TestSchemaMigrations:
    """Tests for the numbered schema-migration mechanism."""

    def test_schema_version_set_after_init(self, settings_override) -> None:
        # A fresh DB must be stamped with the latest schema version.
        service = StorageService()
        with service._connect() as conn:
            assert service._get_schema_version(conn) == StorageService.SCHEMA_VERSION

    def test_migrations_applied_exactly_once(
        self, settings_override, monkeypatch
    ) -> None:
        # First init applies the baseline migration; a second _ensure_db() on the
        # already-migrated DB must be a no-op (version unchanged, not re-applied).
        service = StorageService()

        calls = {"count": 0}
        original = service._migration_v1

        def counting_baseline(conn):
            calls["count"] += 1
            return original(conn)

        monkeypatch.setattr(service, "_migration_v1", counting_baseline)
        service._ensure_db()  # version already == SCHEMA_VERSION, must skip

        assert calls["count"] == 0
        with service._connect() as conn:
            assert service._get_schema_version(conn) == StorageService.SCHEMA_VERSION

    def test_legacy_db_without_version_gets_stamped(self, settings_override) -> None:
        # Simulate a pre-existing prod DB created before versioning: the schema is
        # fully built but schema_version is missing -> must be created and stamped
        # without re-running anything destructively.
        service = StorageService()
        with service._connect() as conn:
            conn.execute("DROP TABLE schema_version")
            conn.commit()
            assert service._get_schema_version(conn) == 0

        # Re-running ensures the baseline (idempotent) and re-stamps the version.
        service._ensure_db()
        with service._connect() as conn:
            assert service._get_schema_version(conn) == StorageService.SCHEMA_VERSION

    def test_version_increases_monotonically(self, settings_override) -> None:
        # Append a fake new migration past the latest version and verify only the
        # new step is applied, the version is bumped, and it runs exactly once
        # (all already-applied steps are skipped).
        service = StorageService()
        applied = []

        next_version = StorageService.SCHEMA_VERSION + 1

        def fake_next(conn):
            applied.append(next_version)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _mig_probe (id INTEGER PRIMARY KEY)"
            )

        with service._connect() as conn:
            current = service._get_schema_version(conn)
            assert current == StorageService.SCHEMA_VERSION  # all baselines applied
            migrations = [
                (1, service._migration_v1),
                (2, service._migration_v2),
                (3, service._migration_v3),
                (next_version, fake_next),
            ]
            for version, migrate in migrations:
                if version <= current:
                    continue
                migrate(conn)
                service._set_schema_version(conn, version)
                conn.commit()
                current = version

        assert applied == [next_version]  # existing steps skipped, new one applied once
        with service._connect() as conn:
            assert service._get_schema_version(conn) == next_version
            # Cleanup so the shared temp DB stays clean for other tests.
            conn.execute("DROP TABLE IF EXISTS _mig_probe")
            service._set_schema_version(conn, StorageService.SCHEMA_VERSION)
            conn.commit()


class TestRatingRefreshSelection:
    """Выборка тикеров для ночного обхода кредитных рейтингов."""

    @pytest.fixture
    def service(self, settings_override) -> StorageService:
        return StorageService()

    def test_custom_items_excluded_from_rating_refresh(
        self, service: StorageService
    ) -> None:
        """Внебиржевые бумаги не должны попадать в обход рейтингов.

        Регрессия: «тикер» custom-бумаги — произвольная подпись
        пользователя, она подставлялась в URL SmartLab. Тот на любой
        мусорный путь отдаёт HTTP 200 со страницей-списком (не 404),
        и парсер присваивал бумаге рейтинг с чужой страницы: все 8
        таких позиций на проде получили "D" — дефолт, в том числе
        «Газпром нефть» и «Черкизово».
        """
        service.add_item(
            ticker="SBER", instrument_type="stock", quantity=1,
            purchase_price=100.0, portfolio_id=TEST_PORTFOLIO_ID,
        )
        service.add_item(
            ticker="ТАК СЕБЕ", instrument_type="bond", quantity=1,
            purchase_price=100.0, portfolio_id=TEST_PORTFOLIO_ID,
            source="custom",
        )

        tickers = {i["ticker"] for i in service.get_all_portfolio_items_for_rating()}

        assert "SBER" in tickers, "биржевая бумага обязана остаться в обходе"
        assert "ТАК СЕБЕ" not in tickers, (
            "произвольная подпись пользователя не должна уходить в SmartLab"
        )

    def test_mixed_ticker_still_refreshed(self, service: StorageService) -> None:
        """Тикер, который у одного пользователя биржевой, а у другого custom.

        Фильтровать надо по составу ВСЕЙ группы: если хоть одна позиция
        биржевая, рейтинг нужен. Наивный `MIN(source)='custom'` выкинул бы
        такую бумагу из обхода целиком.
        """
        service.add_item(
            ticker="RU000A10AU73", instrument_type="bond", quantity=1,
            purchase_price=100.0, portfolio_id=TEST_PORTFOLIO_ID,
            source="custom",
        )
        service.add_item(
            ticker="RU000A10AU73", instrument_type="bond", quantity=1,
            purchase_price=100.0, portfolio_id=TEST_PORTFOLIO_ID,
            source="tbank",
        )

        tickers = {i["ticker"] for i in service.get_all_portfolio_items_for_rating()}

        assert "RU000A10AU73" in tickers, (
            "у группы есть биржевая позиция — рейтинг обновлять надо"
        )
