from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from app.exceptions import PriceNotFoundError, ValidationError
from app.services.portfolio_service import portfolio_service, storage_service


async def test_no_quote_without_partial_add(monkeypatch, caplog):
    monkeypatch.setattr(portfolio_service, 'validate', AsyncMock(return_value=SimpleNamespace(
        validated=True, instrument_type='bond')))
    monkeypatch.setattr(portfolio_service, '_fetch_snapshot_and_price', AsyncMock(
        side_effect=PriceNotFoundError('TEST', 'bond')))
    add = Mock()
    monkeypatch.setattr(storage_service, 'add_item', add)
    with pytest.raises(ValidationError) as exc:
        await portfolio_service.add_instrument(1, SimpleNamespace(
            ticker='TEST', is_custom=False, quantity=1, purchase_price=None))
    assert 'Позиция не добавлена' in exc.value.detail
    assert not any(r.exc_info for r in caplog.records)
    add.assert_not_called()
