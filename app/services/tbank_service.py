"""T-Bank Invest API integration for portfolio import and sync.

Uses T-Bank REST API (no SDK). Token is passed per-request or decrypted from DB.
"""

import asyncio
import json
import logging
import re
import ssl
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import certifi
import httpx

if TYPE_CHECKING:
    from app.services.storage_service import StorageService

logger = logging.getLogger(__name__)

# С 07.08.2026 invest-public-api.tbank.ru отдаёт сертификат, выпущенный
# «Russian Trusted Root CA» (Минцифры). Этого корня нет ни в certifi, ни в
# системном хранилище Ubuntu, поэтому проверка падала с
# CERTIFICATE_VERIFY_FAILED и синк не работал вовсе.
#
# Доверие расширяется ТОЛЬКО для клиента T-Bank: контекст берёт обычные
# корни certifi ПЛЮС корень Минцифры. Остальные исходящие запросы
# (MOEX, ЮKassa, Telegram) продолжают использовать certifi без изменений.
# Проверка сертификата не отключается — verify=False недопустим.
_RU_ROOT_CA = Path(__file__).resolve().parents[2] / "certs" / "russian_trusted_root_ca.pem"


@lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """SSL context trusting the usual CAs plus the Russian Trusted Root CA."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    if _RU_ROOT_CA.is_file():
        try:
            ctx.load_verify_locations(cafile=str(_RU_ROOT_CA))
        except ssl.SSLError:
            logger.exception("Не удалось загрузить корневой сертификат %s", _RU_ROOT_CA)
    else:
        logger.error(
            "Корневой сертификат %s не найден — TLS к T-Bank API работать не будет",
            _RU_ROOT_CA,
        )
    return ctx


_BASE = "https://invest-public-api.tbank.ru/rest"
_ACCOUNTS_URL = f"{_BASE}/tinkoff.public.invest.api.contract.v1.UsersService/GetAccounts"
_PORTFOLIO_URL = f"{_BASE}/tinkoff.public.invest.api.contract.v1.OperationsService/GetPortfolio"
_OPERATIONS_URL = f"{_BASE}/tinkoff.public.invest.api.contract.v1.OperationsService/GetOperationsByCursor"

# Retries for transient network failures. Kept short: the sync loop runs every
# 10 minutes, so a long backoff would just collide with the next cycle.
_RETRY_ATTEMPTS = 3
_RETRY_DELAYS = (1.0, 3.0)  # pauses between attempts 1→2 and 2→3

# figi, у которых брокер не отдаёт ни средней, ни текущей цены (заблокированная
# или делистингованная бумага). Состояние постоянное, а синк идёт раз в 10 минут:
# одна такая позиция давала 142 одинаковых WARNING в сутки. Предупреждаем один
# раз за жизнь процесса, дальше DEBUG.
_no_price_warned: set[str] = set()

# T-Bank REST API returns lowercase instrument types
_TYPE_MAP = {
    "bond": "bond",
    "share": "stock",
}


class TBankError(Exception):
    """T-Bank API error with a user-facing message."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


_HISTORY_SECONDS = 90
_HISTORY_PAGES = 12
_HISTORY_BYTES = 16 * 1024 * 1024


class HistoryLimit(TBankError):
    pass


class DuplicateCoupon(TBankError):
    pass


def _money_value(mv: dict | None) -> float:
    if not mv:
        return 0.0
    return int(mv.get("units") or 0) + int(mv.get("nano") or 0) / 1_000_000_000


def _quotation(q: dict | None) -> float:
    if not q:
        return 0.0
    return int(q.get("units") or 0) + int(q.get("nano") or 0) / 1_000_000_000


def _coupon_minor(payment: dict) -> int:
    """MoneyValue in hundredths of the original currency. Never infer an FX rate."""
    if not re.fullmatch("[a-zA-Z]{3}", payment.get("currency", "")):
        raise ValueError("Expected coupon currency")
    units, nano = str(payment.get("units", "0")), str(payment.get("nano", 0))
    if not units.isdigit() or not nano.isdigit() or int(nano) >= 1_000_000_000:
        raise ValueError("Invalid coupon amount")
    kopecks, rest = divmod(int(nano), 10_000_000)
    minor = int(units) * 100 + kopecks
    if rest or not 0 < minor < 2**63:
        raise ValueError("Invalid coupon precision or amount")
    return minor


def _instant(value: str) -> datetime:
    # Python 3.10 accepts only three or six subsecond digits. Tied fills
    # after truncation are ambiguous and are left for review.
    value = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("Missing time zone")
    return when


def _covers_prior(data: dict, prior: dict) -> bool:
    """An earlier known purchase or a lost payment indicates a truncated journal."""
    if data.get("coupons", 0) < prior.get("coupons_total", 0):
        return False
    if not prior.get("first_buy_date"):
        return True
    try:
        return _instant(data["first_buy"]) <= _instant(prior["first_buy_date"])
    except (KeyError, TypeError, ValueError):
        return False


def _rub_minor(value: dict) -> int:
    if value["currency"].lower() != "rub":
        raise ValueError("Unsupported redemption currency")
    units, nano = int(str(value["units"])), int(str(value.get("nano", 0)))
    if abs(nano) >= 10**9 or nano % 10**7 or units * nano < 0:
        raise ValueError("Invalid money precision")
    return units * 100 + nano // 10**7


def _redemption(item, ops, bonds, snapshot):
    """Prove a RUB redemption by replaying signed cash flows and outstanding face value."""
    figi, ticker = item["figi"], item["ticker"]
    bond = bonds[figi]
    isin = bond["isin"]
    face = _rub_minor(bond["initialNominal"])
    if item["instrument_type"] != "bond" or not isin or face <= 0:
        return None
    for key, card in bonds.items():
        if (card["figi"] != key or card["isin"] != isin
                or ticker not in (isin, card.get("ticker"))
                or _rub_minor(card["initialNominal"]) != face or _rub_minor(card["nominal"]) != 0):
            return None
    trades, fees = {}, {}
    qty = cost = sales = paid = final_paid = 0
    final = None
    seen = set()
    for op in sorted(ops, key=lambda o: _instant(o["date"])):
        kind = op["operation_type"].removeprefix("OPERATION_TYPE_")
        when = _instant(op["date"])
        if (op.get("ticker") != ticker or op.get("instrumentType") != "bond"
                or when >= snapshot or op["figi"] not in bonds or op["id"] in seen):
            return None
        seen.add(op["id"])
        if kind == "COUPON" and op.get("coupon_currency") != "rub":
            return None
        if kind in ("COUPON", "BOND_TAX", "TAX"):
            continue
        amount = _rub_minor(op["cash_flow"])
        if kind in ("BUY", "BUY_CARD", "SELL", "SELL_CARD"):
            # Executed orders may have an unfilled remainder. Only fills change holdings.
            units = int(str(op["quantityDone"]))
            rest = int(str(op["quantityRest"]))
            if final or units <= 0 or rest < 0 or units + rest != int(str(op["quantity"])):
                return None
            if kind.startswith("BUY"):
                if amount >= 0:
                    return None
                qty += units
                cost -= amount
            else:
                if amount <= 0 or units > qty:
                    return None
                qty -= units
                sales += amount
            trades[op["id"]] = _rub_minor(op["commission"]) if op.get("commission") else None
        elif kind == "BROKER_FEE":
            parent = op["parentOperationId"]
            if not parent or parent in fees or amount >= 0:
                return None
            fees[parent] = amount
        elif kind in ("BOND_REPAYMENT", "BOND_REPAYMENT_FULL"):
            if amount <= 0 or qty <= 0:
                return None
            if kind == "BOND_REPAYMENT":
                # Later purchases acquire the already amortized face value.
                per_unit, rest = divmod(amount, qty)
                if final or rest or per_unit >= face:
                    return None
                face -= per_unit
            else:
                final = op
                final_paid += amount
            paid += amount
        else:
            return None
    if (not final or final_paid != face * qty or not fees.keys() <= trades.keys()
            or (item.get("quantity") is not None and qty != item["quantity"])):
        return None
    commission = 0
    for key, embedded in trades.items():
        fee = fees.get(key, embedded)
        if fee is None or fee > 0 or (embedded is not None and embedded != fee):
            return None
        commission -= fee
    return dict(figi=figi, ticker=ticker, operation_id=final["id"], redeemed_at=final["date"],
                cost_minor=cost, fee_minor=commission, principal_minor=paid, sale_minor=sales,
                isin=isin, name=bond.get("name") or ticker, aliases=json.dumps(sorted(bonds)))


def _confirmed_close(item: dict, operations: list[dict], seen: str, snapshot: datetime) -> bool:
    """Prove a full exit from the broker journal.

    Two proven regimes, both requiring executed BUY/SELL fills (an unfilled
    order remainder never changes holdings) and a replay that never goes
    short and ends flat:
    * fresh — sells executed after the previous observation, no buys after it;
    * historical — every fill executed before the previous observation, and
      the local row matches the holdings at some sale boundary. A sync that
      missed the sale window (including staged sales frozen mid-exit) must
      not pin a proven exit in manual review.
    Tied fills sharing one timestamp are accepted only when each carries a
    unique trade number: multi-fill orders report a single execution time.
    """
    try:
        checkpoint = _instant(seen)
        fills: dict[datetime, Decimal] = {}
        fill_numbered: dict[datetime, bool] = {}
        trade_ids = set()
        for op in operations:
            kind = op["operation_type"]
            if kind in {"OPERATION_TYPE_COUPON", "OPERATION_TYPE_BROKER_FEE",
                        "OPERATION_TYPE_TAX", "OPERATION_TYPE_BOND_TAX"}:
                continue
            if kind in {"OPERATION_TYPE_BUY", "OPERATION_TYPE_BUY_CARD"}:
                sign = 1
            elif kind in {"OPERATION_TYPE_SELL", "OPERATION_TYPE_SELL_CARD"}:
                sign = -1
            else:
                return False  # Transfers, redemptions and unknown movements need review.
            if (_TYPE_MAP.get(op["instrumentType"]) != item["instrument_type"]
                    or op["ticker"] != item["ticker"]):
                return False
            # Executed orders may have an unfilled remainder. Only fills change holdings.
            qty = Decimal(op["quantity"])
            done = Decimal(op["quantityDone"])
            rest = Decimal(op["quantityRest"])
            if qty <= 0 or done <= 0 or rest < 0 or done + rest != qty:
                return False
            # The order timestamp can precede execution, including across a sync.
            order = _instant(op["date"])
            executed = Decimal(0)
            for trade in op["tradesInfo"]["trades"]:
                num = trade.get("num")
                if num:
                    if num in trade_ids:
                        return False
                    trade_ids.add(num)
                when = _instant(trade["date"])
                units = Decimal(trade["quantity"])
                if units <= 0 or when == checkpoint or not order <= when < snapshot:
                    return False
                if when in fills:
                    # Same-instant fills are unambiguous only with unique trade numbers.
                    if not num or not fill_numbered[when]:
                        return False
                    fills[when] += sign * units
                else:
                    fills[when] = sign * units
                    fill_numbered[when] = bool(num)
                executed += units
            if executed != done:
                return False

        historical = all(when < checkpoint for when in fills)
        balance = Decimal(0)
        local = Decimal(str(item["quantity"]))
        after_checkpoint = False
        sold = False
        # Holdings at a sale boundary (before or after any sale group). A row
        # frozen mid-exit by staged sales across syncs matches one of them.
        sale_boundaries: set[Decimal] = set()
        for when, change in sorted(fills.items()):
            if when > checkpoint:
                if change > 0 or (not after_checkpoint and balance != local):
                    return False
                after_checkpoint = True
            elif historical and change < 0:
                sale_boundaries.add(balance)
                sold = True
            balance += change
            if balance < 0:
                return False
            if historical and change < 0:
                sale_boundaries.add(balance)
        if after_checkpoint:
            return balance == 0
        return historical and sold and balance == 0 and local in sale_boundaries
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        return False


_shared_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    """Один HTTP-клиент на процесс для всех синков T-Bank.

    TBankService создаётся на каждый синк (per-request), поэтому клиент
    нельзя держать в экземпляре — он общий на уровне модуля. Раньше на
    каждый POST открывался свой AsyncClient: пул соединений и TLS-сессия
    строились заново, а память после закрытия не возвращалась ОС
    (замерено: ~700 КБ на SSL-контекст). Сам контекст уже кэширован
    через lru_cache, теперь переиспользуется и соединение.
    """
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=10.0),
            verify=_ssl_context(),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
    return _shared_client


async def aclose_client() -> None:
    """Закрыть общий клиент (вызывается на shutdown приложения)."""
    global _shared_client
    if _shared_client is not None and not _shared_client.is_closed:
        await _shared_client.aclose()
    _shared_client = None


class TBankService:
    """Per-request service for reading T-Bank portfolio data."""

    def __init__(self, token: str) -> None:
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    async def _post(self, url: str, payload: dict, timeout: float = 15) -> httpx.Response:
        """POST to the T-Bank API, retrying transient network failures.

        A single ConnectTimeout used to fail the whole sync and leave the
        portfolio stale for a full 10-minute cycle (observed on prod
        2026-08-08 04:41). Only connection-level errors are retried: HTTP
        errors surface as TBankError from _check_response and must NOT be
        repeated — a 401 disables sync on purpose, and hammering a 429
        rate-limit makes it worse.
        """
        last_exc: httpx.RequestError | None = None
        for attempt in range(_RETRY_ATTEMPTS):
            try:
                client = _get_client()
                if url == _OPERATIONS_URL:
                    async with client.stream("POST", url, json=payload, headers=self._headers,
                                             timeout=timeout) as response:
                        data = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            if len(data) + len(chunk) > _HISTORY_BYTES:
                                raise HistoryLimit("Превышен лимит объёма истории. Портфель не изменён.")
                            data.extend(chunk)
                        return httpx.Response(response.status_code, content=bytes(data))
                return await client.post(
                    url, json=payload, headers=self._headers, timeout=timeout
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                    httpx.WriteTimeout, httpx.PoolTimeout, httpx.RemoteProtocolError) as exc:
                last_exc = exc
                if attempt + 1 < _RETRY_ATTEMPTS:
                    delay = _RETRY_DELAYS[attempt]
                    logger.warning(
                        "T-Bank %s: %s (попытка %d/%d), повтор через %.1fс",
                        url.rsplit("/", 1)[-1], type(exc).__name__,
                        attempt + 1, _RETRY_ATTEMPTS, delay,
                    )
                    await asyncio.sleep(delay)
        raise TBankError(
            f"Т-Банк API недоступен после {_RETRY_ATTEMPTS} попыток: {last_exc}"
        )

    def _check_response(self, resp: httpx.Response) -> None:
        if resp.status_code == 401:
            raise TBankError("Неверный токен Т-Банка")
        if resp.status_code == 429:
            raise TBankError("Лимит запросов к Т-Банк API превышен, попробуйте позже")
        if resp.status_code >= 400:
            detail = ""
            try:
                detail = resp.json().get("message", "")
            except Exception:
                pass
            raise TBankError(f"Ошибка Т-Банк API: {resp.status_code} {detail}".strip())

    async def get_accounts(self) -> list[dict]:
        """Return [{id, name, type}] for the token."""
        resp = await self._post(_ACCOUNTS_URL, {})
        self._check_response(resp)
        return [
            {"id": a["id"], "name": a.get("name", ""), "type": a.get("type", "")}
            for a in resp.json().get("accounts", [])
        ]

    async def get_positions(self, account_id: str) -> list[dict]:
        """Return raw positions list from GetPortfolio."""
        resp = await self._post(_PORTFOLIO_URL, {"accountId": account_id})
        self._check_response(resp)
        return resp.json().get("positions", [])

    async def get_portfolio_full(self, account_id: str) -> tuple[list[dict], list[dict]]:
        """Return (positions, cash) from GetPortfolio.

        cash is a list of {currency, amount} extracted from positions with
        instrumentType=='currency'. Currency code is parsed from ticker prefix
        (T-Bank uses RUB000UTSTOM / USD000UTSTOM / EUR_RUB__TOM / CNYRUB_TOM …).
        """
        resp = await self._post(_PORTFOLIO_URL, {"accountId": account_id})
        self._check_response(resp)
        data = resp.json()
        if not isinstance(data, dict):
            return [], []
        positions = data.get("positions")
        if data.get("accountId") != account_id or not isinstance(positions, list) or not positions:
            return [], []
        for pos in positions:
            if (not isinstance(pos, dict) or not pos.get("instrumentType")
                    or not isinstance(pos.get("quantity"), dict)
                    or not ("units" in pos["quantity"] or "nano" in pos["quantity"])):
                return [], []
        for field, kind in (("totalAmountBonds", "bond"), ("totalAmountShares", "share")):
            if _money_value(data.get(field)) and not any(p["instrumentType"] == kind for p in positions):
                return [], []
        cash: list[dict] = []
        for pos in positions:
            if pos.get("instrumentType") != "currency":
                continue
            amount = _quotation(pos.get("quantity"))
            if amount == 0:
                continue
            ticker = (pos.get("ticker") or "").upper()
            currency = ticker[:3] if len(ticker) >= 3 else ""
            if not currency:
                return [], []
            cash.append({"currency": currency, "amount": round(amount, 2)})
        return positions, cash

    async def get_operations(self, account_id: str, from_date: str, to_date: str) -> list[dict]:
        """Only a complete, account-scoped journal can replace absolute coupon totals."""
        payload = {"accountId": account_id, "from": from_date, "to": to_date,
                   "state": "OPERATION_STATE_EXECUTED", "limit": 1000, "withoutTrades": False}
        cursors, ids = set(), set()
        deadline = asyncio.get_running_loop().time() + _HISTORY_SECONDS
        remaining = _HISTORY_BYTES
        out: list[dict] = []
        while True:
            if len(cursors) >= _HISTORY_PAGES:
                raise HistoryLimit("Превышен лимит страниц истории. Портфель не изменён.")
            try:
                resp = await asyncio.wait_for(self._post(_OPERATIONS_URL, payload, timeout=30),
                                              deadline - asyncio.get_running_loop().time())
            except asyncio.TimeoutError as exc:
                raise HistoryLimit("Истекло время загрузки истории. Портфель не изменён.") from exc
            self._check_response(resp)
            remaining -= len(resp.content)
            if remaining < 0:
                raise HistoryLimit("Превышен лимит объёма истории. Портфель не изменён.")
            page = resp.json()
            if not isinstance(page.get("items"), list) or (cursors and not page["items"]):
                raise TBankError("Нет списка операций Т-Банка")
            if len(page["items"]) > payload["limit"]:
                raise HistoryLimit("Некорректный размер страницы истории")
            for op in page["items"]:
                if (op.get("type") == "OPERATION_TYPE_COUPON" and op.get("id") in ids
                        and op.get("brokerAccountId") == account_id):
                    raise DuplicateCoupon("Повтор операции выплаты купона")
                if (op.get("brokerAccountId") != account_id or op.get("state") != payload["state"]
                        or not op.get("id") or op["id"] in ids or not op.get("type")
                        or (not op.get("figi") and op["type"].startswith((
                            "OPERATION_TYPE_BUY", "OPERATION_TYPE_SELL",
                            "OPERATION_TYPE_INPUT_SECURITIES", "OPERATION_TYPE_OUTPUT_SECURITIES",
                        )))):
                    raise TBankError("Не удалось сверить операции Т-Банка")
                ids.add(op["id"])
                if op["type"] == "OPERATION_TYPE_COUPON":
                    if (not isinstance(op["id"], str) or not op["id"].strip()
                            or not isinstance(op.get("figi"), str) or not op["figi"].strip()
                            or op.get("instrumentType") not in (None, "bond")
                            or _instant(op["date"]) > _instant(to_date)):
                        raise TBankError("Invalid coupon identity or date")
                    op["coupon_currency"] = op["payment"]["currency"].lower()
                    op["coupon_minor"] = _coupon_minor(op["payment"])
                # Retain only fields needed for matching fills and coupon accounting.
                row = {k: op[k] for k in ("id", "figi", "ticker", "date", "instrumentType", "quantity",
                                         "quantityRest", "quantityDone", "tradesInfo", "coupon_currency", "assetUid", "name",
                                         "coupon_minor", "commission", "parentOperationId") if k in op}
                row["cash_flow"] = op.get("payment")
                row.update(operation_type=op["type"], payment=_money_value(op.get("payment")))
                out.append(row)
            if page.get("hasNext") is False:
                return out
            cursor = page.get("nextCursor")
            if page.get("hasNext") is not True or not page["items"] or not cursor or cursor in cursors:
                raise TBankError("Неполная история операций Т-Банка")
            cursors.add(cursor)
            payload["cursor"] = cursor

    @staticmethod
    def _operations_to_coupons_and_buys(operations: list[dict]) -> dict[str, dict]:
        """Aggregate operations by figi → {coupons, first_buy, has_sell, last_sell}.

        Historical sale flags are descriptive only. They do not establish a zero balance.
        """
        agg: dict[str, dict] = {}
        for op in operations:
            figi = op.get("figi")
            if not figi:
                continue
            entry = agg.setdefault(
                figi, {"coupons": 0.0, "first_buy": None, "has_sell": False, "last_sell": None}
            )
            otype = op.get("operation_type", "")
            if otype == "OPERATION_TYPE_COUPON":
                if op.get("coupon_currency", "rub") == "rub":
                    entry["coupons"] += float(op.get("payment") or 0.0)
            elif otype in ("OPERATION_TYPE_BUY", "OPERATION_TYPE_BUY_CARD"):
                d = op.get("date") or ""
                if d and (entry["first_buy"] is None or d < entry["first_buy"]):
                    entry["first_buy"] = d
            elif otype in ("OPERATION_TYPE_SELL", "OPERATION_TYPE_SELL_CARD"):
                entry["has_sell"] = True
                d = op.get("date") or ""
                if d and (entry["last_sell"] is None or d > entry["last_sell"]):
                    entry["last_sell"] = d
        for entry in agg.values():
            entry["coupons"] = round(entry["coupons"], 2)
        return agg

    @staticmethod
    def _positions_to_items(positions: list[dict]) -> list[dict]:
        """Convert raw T-Bank positions into importable items."""
        items: list[dict] = []
        for pos in positions:
            instrument_type = _TYPE_MAP.get(pos.get("instrumentType", ""))
            if instrument_type is None:
                continue

            quantity = _quotation(pos.get("quantity"))
            if quantity <= 0:
                continue

            purchase_price = _money_value(pos.get("averagePositionPrice"))
            if purchase_price <= 0:
                purchase_price = _money_value(pos.get("currentPrice"))
            if purchase_price <= 0:
                figi = pos.get("figi") or ""
                level = logging.DEBUG if figi in _no_price_warned else logging.WARNING
                _no_price_warned.add(figi)
                logger.log(level, "No price for figi=%s, skipping", figi)
                continue

            ticker = pos.get("ticker", "")
            if not ticker:
                logger.warning("No ticker for figi=%s, skipping", pos.get("figi"))
                continue

            items.append({
                "ticker": ticker.upper(),
                "instrument_type": instrument_type,
                "quantity": quantity,
                "purchase_price": round(purchase_price, 2),
                "figi": pos.get("figi") or None,
            })
        return items

    async def import_account(self, account_id: str) -> list[dict]:
        """Fetch positions and return importable items.

        Returns list of {ticker, instrument_type, quantity, purchase_price}.
        Skips unsupported types and zero-quantity positions.
        Ticker is taken directly from the position data (T-Bank REST API includes it).
        """
        positions = await self.get_positions(account_id)
        return self._positions_to_items(positions)

    async def _verify_redemptions(self, items, journal, account_id, snapshot, positions, known):
        result = {}
        groups = defaultdict(set)
        candidates = {}
        active = {i["ticker"]: i for i in items}
        for figi, rows in journal.items():
            for op in rows:
                ticker = op.get("ticker")
                if not ticker:
                    continue
                groups[ticker].add(figi)
                if (op["operation_type"] == "OPERATION_TYPE_BOND_REPAYMENT_FULL"
                        and op.get("instrumentType") == "bond" and ticker not in known):
                    candidates[ticker] = dict(figi=figi, ticker=ticker, instrument_type="bond")
        if not candidates:
            return result
        balances = await self._post(f"{_BASE}/tinkoff.public.invest.api.contract.v1.OperationsService/GetPositions",
                                    {"accountId": account_id})
        self._check_response(balances)
        data = balances.json()
        if (data.get("limitsLoadingInProgress") is not False or not isinstance(data.get("securities"), list)
                or data.get("accountId", account_id) != account_id):
            return result
        remaining = 10
        for ticker, candidate in candidates.items():
            refs = groups[ticker]
            item = active.get(ticker, candidate)
            if not all(refs) or item["figi"] not in refs or len(refs) > remaining:
                continue
            if any(not p.get("figi") for p in data["securities"]) or any(
                    p.get("figi") in refs or p.get("ticker") == ticker for p in positions + data["securities"]):
                continue
            if any(i["figi"] in refs and i["ticker"] != ticker for i in items):
                continue
            cards = {}
            for key in refs:
                remaining -= 1
                response = await self._post(f"{_BASE}/tinkoff.public.invest.api.contract.v1.InstrumentsService/BondBy",
                                            {"idType": "INSTRUMENT_ID_TYPE_FIGI", "id": key})
                self._check_response(response)
                cards[key] = response.json()["instrument"]
            ops = [op for key in refs for op in journal[key]]
            record = _redemption(item, ops, cards, snapshot)
            if record:
                result[item["figi"]] = record
        return result

    async def sync_portfolio(
        self,
        portfolio_id: int,
        account_id: str,
        bonds_only: bool,
        storage: "StorageService",
        *, source: str = "unknown",
    ) -> dict:
        """Sync unambiguous positions. Only a reconciled full exit can close a row."""
        from app.services.cache_service import cache_service

        cfg = storage.get_sync_config(portfolio_id)
        if (not cfg or not cfg["sync_enabled"] or cfg["tbank_account_id"] != account_id
                or cfg["bonds_only"] != bonds_only):
            raise TBankError("Параметры синхронизации изменились")

        def current_items():
            return [i for i in storage.get_tbank_items(portfolio_id)
                    if not bonds_only or i["instrument_type"] == "bond"]

        db_items = current_items()
        snapshot = datetime.now(timezone.utc)
        positions, cash = await self.get_portfolio_full(account_id)
        if not positions:
            return {"added": 0, "updated": 0, "removed": 0, "cash": [],
                    "removed_candidates": [],
                    "errors": ["неполный ответ по счёту"]}

        api_items = [i for i in self._positions_to_items(positions)
                     if not bonds_only or i["instrument_type"] == "bond"]
        errors: list[str] = []
        journal = defaultdict(list)
        journal_figis = defaultdict(set)
        totals = {}
        check = None
        since = snapshot - timedelta(days=5 * 365)
        until = datetime.now(timezone.utc)
        try:
            opened = storage.sales_since(portfolio_id, account_id)
            if opened:
                since = _instant(opened)
            else:
                accounts = await self._post(_ACCOUNTS_URL, {})
                self._check_response(accounts)
                account, = [a for a in accounts.json()["accounts"] if a["id"] == account_id]
                if account.get("openedDate"):
                    since = _instant(account["openedDate"])
            operations = await self.get_operations(
                account_id, since.isoformat(), until.isoformat(),
            )
            for op in operations:
                journal[op.get("figi")].append(op)
                if op.get("ticker"):
                    journal_figis[op["ticker"].upper()].add(op.get("figi"))
            totals = self._operations_to_coupons_and_buys(operations)
        except HistoryLimit:
            raise
        except Exception as exc:
            if isinstance(exc, DuplicateCoupon):
                check = "duplicate"
            logger.warning("T-Bank journal unavailable for portfolio_id=%d: %s", portfolio_id, type(exc).__name__)
            errors.append("история операций")

        redemptions = {}
        if not errors:
            known = storage.redeemed_tickers(portfolio_id, account_id)
            try:
                redemptions = await asyncio.wait_for(
                    self._verify_redemptions(db_items, journal, account_id, snapshot, positions, known), timeout=20)
            except (TBankError, KeyError, ValueError, TypeError, AttributeError, asyncio.TimeoutError, OverflowError):
                logger.warning("Redemption needs reconciliation for portfolio_id=%d", portfolio_id)

        # No writes before the broker round trips finish. A stale response must
        # not apply to a disabled/reconfigured account or an edited position.
        if cfg != storage.get_sync_config(portfolio_id) or db_items != current_items():
            raise TBankError("Портфель изменился во время сверки. Повторите синхронизацию")

        db_map = {i["ticker"]: i for i in db_items}
        raw = [p for p in positions if p["instrumentType"] == "bond"
               or (not bonds_only and p["instrumentType"] == "share")]
        tickers = Counter((p.get("ticker") or "").upper() for p in raw)
        figis = Counter(p.get("figi") for p in positions)
        db_tickers = Counter(i["ticker"] for i in db_items)
        db_figis = Counter(i["figi"] for i in db_items)
        added = updated = removed = 0
        present = set()
        previous = storage.get_tbank_coupons(portfolio_id)
        receipts = {}
        if not errors:
            try:
                events = [
                    (op["id"], op["figi"], _instant(op["date"]).astimezone(timezone.utc).isoformat(),
                     op["coupon_currency"], op["coupon_minor"])
                    for op in operations if op["operation_type"] == "OPERATION_TYPE_COUPON"
                ]
                check = (events, since.isoformat(), until.isoformat())
                receipts = storage.merge_coupon_events(portfolio_id, account_id, events)
                # Compare RUB to RUB when upgrading an old mixed-currency projection.
                for figi, rub in storage.currency_overrides(portfolio_id).items():
                    if figi in previous:
                        previous[figi]["coupons_total"] = rub
            except Exception as exc:
                check = "conflict" if isinstance(exc, ValueError) else "unavailable"
                logger.warning("Coupon journal rejected: %s", type(exc).__name__)
                errors.append("журнал купонов")
                totals = {}

        for item in api_items:
            ticker, figi = item["ticker"], item["figi"]
            old = db_map.get(ticker)
            if (not figi or tickers[ticker] != 1 or figis[figi] != 1 or db_tickers[ticker] > 1
                    or db_figis[figi] > 1 or (db_figis[figi] and (not old or old["figi"] != figi))
                    or (old and (old["instrument_type"] != item["instrument_type"]
                                 or old["figi"] not in (None, "", figi)))):
                errors.append(ticker)
                continue
            present.add(ticker)
            try:
                if old is None:
                    storage.add_item(**item, portfolio_id=portfolio_id, source="tbank")
                    added += 1
                elif (old["quantity"] != item["quantity"] or not old["figi"]
                      or abs(old["purchase_price"] - item["purchase_price"]) > 0.01):
                    if not storage.update_item(old["id"], portfolio_id, item["quantity"],
                                               item["purchase_price"], figi=figi):
                        errors.append(ticker)
                        continue
                    updated += 1

                # Never replay a sold/missing FIGI or shrink a known total when
                # the rolling history window no longer includes earlier payments.
                data = totals.get(figi)
                if not data and figi in receipts:
                    data = {"first_buy": None}
                if data:
                    prior = previous.get(figi, {})
                    # Only use accumulated receipts for the active coupon projection.
                    # Closing a position still requires the original broker journal.
                    if figi in receipts:
                        data = dict(data, coupons=receipts[figi] / 100)
                        prior_buy = prior.get("first_buy_date")
                        if prior_buy and (
                            not data["first_buy"] or _instant(prior_buy) < _instant(data["first_buy"])
                        ):
                            data["first_buy"] = prior_buy
                    if not _covers_prior(data, prior):
                        errors.append(ticker)
                        continue
                    if (data["coupons"], data["first_buy"]) != (prior.get("coupons_total"), prior.get("first_buy_date")):
                        storage.upsert_tbank_coupons(portfolio_id, figi, data["coupons"], data["first_buy"])
            except Exception as exc:
                logger.warning("T-Bank write failed for %s: %s", ticker, type(exc).__name__)
                errors.append(ticker)

        # A row skipped by the converter is still present at the broker. Never
        # offer to delete it, even if a previous sync had requested confirmation.
        missing = []
        for item in db_items:
            ticker, figi = item["ticker"], item["figi"]
            if ticker in present:
                continue
            if tickers[ticker] or (figi and figis[figi]):
                if ticker not in errors:
                    errors.append(ticker)
                continue
            missing.append(item)
        if len(raw) != len(api_items) and not errors:
            errors.append("неполные данные по бумагам")
        # A filtered raw row, an unexplained second omission or any partial
        # write makes the snapshot unsafe for automatic removals. Proven exits
        # are closed per position: one ambiguous ticker must not pin every
        # other reconciled sale in manual review.
        pending = cfg["last_sync_error"] or ""
        can_redeem = not pending or pending.startswith("PENDING_REMOVAL:")
        closeable = []
        if missing and not errors and cfg["last_operations_sync_at"] and cfg["last_sync_at"]:
            held_figis = set(figis)
            for i in missing:
                figi, ticker = i["figi"], i["ticker"]
                if not (figi and db_tickers[ticker] == db_figis[figi] == 1):
                    continue
                if (can_redeem and figi in redemptions
                        and _covers_prior(totals.get(figi, {}), previous.get(figi, {}))
                        and receipts.get(figi, 0) == sum(
                            op["coupon_minor"] for op in journal[figi]
                            if op.get("coupon_currency") == "rub")):
                    closeable.append(i)
                    continue
                figi_set = journal_figis.get(ticker, set())
                if figi not in figi_set or any(not isinstance(f, str) or not f.strip() for f in figi_set):
                    continue
                other_figis = figi_set - {figi}
                if other_figis & held_figis or any(db_figis.get(f) for f in other_figis):
                    continue  # another board of this ticker is still held — needs review
                if any(op["operation_type"] in ("OPERATION_TYPE_SELL", "OPERATION_TYPE_SELL_CARD")
                       for f in other_figis for op in journal[f]):
                    continue  # the exit must be under the row's own FIGI, not a lookalike
                if len(figi_set) == 1:
                    ops = journal[figi]
                    data, prior = totals.get(figi, {}), previous.get(figi, {})
                else:
                    # A board change (e.g. default restructuring TCS00→TCS97) keeps the
                    # purchases under the old FIGI: reconcile the whole ticker history.
                    seen_ids, ops = set(), []
                    for key in sorted(figi_set):
                        for op in journal[key]:
                            if op["id"] not in seen_ids:
                                seen_ids.add(op["id"])
                                ops.append(op)
                    datas = [totals[f] for f in figi_set if f in totals]
                    priors = [previous[f] for f in figi_set if f in previous]
                    buys = [d["first_buy"] for d in datas if d.get("first_buy")]
                    prior_buys = [p["first_buy_date"] for p in priors if p.get("first_buy_date")]
                    data = {"coupons": round(sum(d.get("coupons", 0) for d in datas), 2),
                            "first_buy": min(buys) if buys else None}
                    prior = {"coupons_total": sum(p.get("coupons_total", 0) for p in priors),
                             "first_buy_date": min(prior_buys) if prior_buys else None}
                if _covers_prior(data, prior) and _confirmed_close(i, ops, cfg["last_sync_at"], snapshot):
                    closeable.append(i)
        if closeable:
            try:
                closed = {i["ticker"] for i in closeable}
                remaining = [i for i in missing if i["ticker"] not in closed]
                partial = None
                if remaining:
                    partial = dict(since=since.isoformat(), operations=operations, positions=positions,
                                   pending={i["ticker"] for i in remaining}, cash=cash)
                removed = storage.close_tbank_items(cfg, closeable, redemptions=redemptions, partial=partial)
                missing = remaining
            except Exception as exc:
                logger.warning("T-Bank close failed for portfolio_id=%d: %s", portfolio_id, type(exc).__name__)
                errors.extend(i["ticker"] for i in missing)

        historical = [r for r in redemptions.values() if r["ticker"] not in db_map]
        if historical and not errors and not missing:
            try:
                storage.record_historical_redemptions(cfg, historical)
            except Exception:
                logger.exception("Historical redemption write failed for portfolio_id=%d", portfolio_id)
                errors.append("история погашений")

        if not missing and not errors:
            try:
                storage.record_sales(cfg, since.isoformat(), operations, positions)
            except Exception:
                logger.warning("Sales reconciliation failed for portfolio_id=%d", portfolio_id)
                errors.append("история продаж")

        if not missing and not errors:
            try:
                storage.update_sync_cash(portfolio_id, json.dumps(cash, ensure_ascii=False))
            except Exception:
                errors.append("остаток средств")
        if not errors:
            try:
                storage.update_operations_sync_at(portfolio_id, until.isoformat())
            except Exception:
                errors.append("время сверки операций")
        cache_service.invalidate(portfolio_id)
        removed_candidates = sorted({i["ticker"] for i in missing})

        logger.info(
            "AUDIT tbank_sync: portfolio_id=%d added=%d updated=%d removed=%d removed_candidates=%d errors=%d source=%s",
            portfolio_id, added, updated, removed, len(removed_candidates), len(errors), source,
        )

        return {
            "added": added,
            "updated": updated,
            "removed": removed,
            "_coupon_check": check,
            "removed_candidates": removed_candidates,
            "errors": errors,
            "cash": cash,
        }
