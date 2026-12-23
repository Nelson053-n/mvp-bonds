import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.storage_service import StorageService
from app.services.tbank_service import TBankService


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [[], ["SELL"], ["BUY", "SELL"], ["SELL", "BUY"], None])
async def test_missing_position_requires_confirmation(history):
    api = TBankService("test")
    api.get_portfolio_full = AsyncMock(return_value=([], []))
    api.get_operations = AsyncMock(
        side_effect=TimeoutError() if history is None else None,
        return_value=[{"figi": "F", "operation_type": "OPERATION_TYPE_" + op,
                       "date": f"2025-01-0{i+1}", "quantity": 1} for i, op in enumerate(history or [])],
    )
    db = Mock()
    db.get_tbank_items.return_value = [
        dict(id=1, ticker="A", instrument_type="bond", figi="F", quantity=10),
        dict(id=2, ticker="B", instrument_type="share", figi="G", quantity=1),
    ]
    for _ in range(2):
        result = await api.sync_portfolio(1, "test", True, db)
        assert result["removed_candidates"] == ["A"]
        assert result["removed"] == 0
    db.delete_item.assert_not_called()
    db.delete_tbank_coupons.assert_not_called()


def test_confirm_is_atomic_and_scoped(tmp_path):
    service = StorageService.__new__(StorageService)
    service.db_path = tmp_path / "review.db"
    pending = "PENDING_REMOVAL:A"
    with service._connect() as db:
        db.executescript("""
            CREATE TABLE portfolio_sync(portfolio_id, last_sync_error);
            INSERT INTO portfolio_sync VALUES(1, 'PENDING_REMOVAL:A');
            CREATE TABLE sync_locks(portfolio_id);
            CREATE TABLE portfolio_items(portfolio_id, ticker, source, deleted_at);
            INSERT INTO portfolio_items VALUES(1,'A','tbank',NULL),(1,'A','manual',NULL),(2,'A','tbank',NULL);
            CREATE TRIGGER fail BEFORE UPDATE ON portfolio_items BEGIN SELECT RAISE(ABORT,'stop'); END;
        """)
    with pytest.raises(sqlite3.IntegrityError):
        service.confirm_tbank_removal(1, pending, ["A"])
    with service._connect() as db:
        assert db.execute("SELECT last_sync_error FROM portfolio_sync").fetchone()[0] == pending
        db.execute("DROP TRIGGER fail")
        db.execute("INSERT INTO sync_locks VALUES(1)")
    assert service.confirm_tbank_removal(1, pending, ["A"]) == -1
    with service._connect() as db:
        db.execute("DELETE FROM sync_locks")
    assert service.confirm_tbank_removal(1, pending, ["A"]) == 1
    assert service.confirm_tbank_removal(1, pending, ["A"]) == -1
    with service._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM portfolio_items WHERE deleted_at IS NULL").fetchone()[0] == 2
