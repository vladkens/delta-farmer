# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | It's not a bug, it's undocumented behavior
import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal, Self, cast

import base58
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from lib import utils
from lib.decorators import bind_log_context, retry, ttl_cache
from lib.http import REQUEST_ERRORS, ApiError, AsyncHttp, HttpMethod
from lib.logger import logger
from lib.models import AccountConfig
from strategy import Order, OrderBook, OrderStatus, Position, ProfileInfo, Side, TradingClient
from strategy.withdrawal import WithdrawalInfo, withdrawal_amount, withdrawal_limit

API_URL = "https://api.pacifica.fi/api/v1"
APP_URL = "https://app.pacifica.fi"
_POINTS_GENESIS = datetime(2025, 9, 4, tzinfo=UTC)

DEFAULT_SLIPPAGE = Decimal("0.5")
SOLSCAN_URL = "https://solscan.io"
# Withdrawals settle in batches with no published schedule.
WITHDRAWAL_TIMEOUT_SEC = 60 * 60
WITHDRAWAL_POLL_DELAY = 10


# https://pacifica.gitbook.io/closed-alpha/api-documentation/api/rest-api/orders/get-order-history
def to_domain_status(s: str) -> OrderStatus:
    s = s.lower()
    if s == "filled":
        return OrderStatus.FILLED
    if s in ("cancelled", "canceled", "rejected"):
        return OrderStatus.CANCELED
    return OrderStatus.OPEN


class PacificaAccount(BaseModel):
    balance: Decimal
    maker_fee: Decimal
    taker_fee: Decimal
    positions_count: int
    orders_count: int
    stop_orders_count: int
    total_margin_used: Decimal


class PacificaWithdrawalAccount(BaseModel):
    balance: Decimal
    available_to_withdraw: Decimal
    daily_withdraw_amount_usd: Decimal
    effective_daily_withdraw_limit_usd: Decimal
    positions_count: int
    orders_count: int


class PacificaBridgeAsset(BaseModel):
    symbol: str
    withdrawal_fee: Decimal = Field(ge=0, allow_inf_nan=False)
    mint: str | None
    decimals: int


class PacificaWithdrawalResult(BaseModel):
    batch_nonce: int
    requested_amount: Decimal
    fee_amount: Decimal


class PacificaWithdrawal(BaseModel):
    batch_nonce: int
    amount: Decimal
    transaction_id: str | None = None


@dataclass(frozen=True)
class SolanaNetwork:
    name: str = "solana"
    chain_id: int | None = None


@dataclass(frozen=True)
class SolanaToken:
    symbol: str
    mint: str
    decimals: int


SOLANA = SolanaNetwork()


class OrderBookItem(BaseModel):
    price: Decimal = Field(..., alias="p")
    amount: Decimal = Field(..., alias="a")
    orders: int = Field(..., alias="n")


class PointsInfo(BaseModel):
    points: Decimal
    referral_points: Decimal
    volume_7d: Decimal
    last_distribution_points: Decimal
    points_boost: Decimal
    rank: int


class PacificaPosition(BaseModel):
    symbol: str
    side: Side
    amount: Decimal
    entry_price: Decimal


class PacificaOrder(BaseModel):
    order_id: int
    symbol: str
    side: Side
    price: Decimal
    initial_amount: Decimal
    filled_amount: Decimal
    cancelled_amount: Decimal
    stop_price: Decimal | None
    order_type: Literal["limit", "market"]
    stop_parent_order_id: int | None
    trigger_price_type: str | None
    reduce_only: bool
    created_at: int
    updated_at: int = Field(validation_alias=AliasChoices("updated_at", "created_at"))
    status: str = Field("open", alias="order_status")


class PacificaTrade(BaseModel):
    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)
    trade_id: int = Field(..., alias="history_id")
    order_id: int | None
    symbol: str
    side: Literal["open_long", "open_short", "close_long", "close_short"]
    price: Decimal
    amount: Decimal
    fee: Decimal
    pnl: Decimal
    event_type: str
    created_at: datetime


class PacificaPoint(BaseModel):
    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)
    start_window: datetime = Field(..., alias="timestamp")
    total_points: Decimal = Field(..., alias="total_points")


def _withdrawal_blocker(account: PacificaWithdrawalAccount) -> str | None:
    if account.positions_count and account.orders_count:
        return "open positions and orders"
    if account.positions_count:
        return "open positions"
    if account.orders_count:
        return "open orders"
    return None


# MARK: Client


@bind_log_context
class PacificaClient:
    exchange = "pacifica"

    @classmethod
    def __type_check(cls) -> type[TradingClient]:
        return PacificaClient

    @classmethod
    def to_week_label(cls, dt: datetime) -> str:
        return utils.to_period_week(dt, genesis=_POINTS_GENESIS)

    @classmethod
    def from_config(cls, cfg: AccountConfig) -> Self:
        return cls(name=cfg.name, seckey=cfg.privkey.get_secret_value(), proxy=cfg.proxy)

    def __init__(self, name: str, seckey: str | list[int], proxy: str | None = None):
        self.keypair = utils.parse_sol_key(seckey, name)
        self.address = str(self.keypair.pubkey())
        self.name = name
        self.http = AsyncHttp(
            baseurl=API_URL,
            headers={"Origin": APP_URL, "Referer": f"{APP_URL}/"},
            proxy=proxy,
        )

    async def _call(self, method: HttpMethod, path: str, **kwargs):
        rep = await self.http.request(method, path, **kwargs)
        if not rep.ok and '"success":' not in rep.text:
            raise ApiError("API error", rep)
        res = rep.json()
        if not res["success"]:
            raise ApiError(res["error"])
        return res

    def _sign(self, op_type: str, op_data: dict):
        dat = {
            "type": op_type,
            "data": op_data,
            "timestamp": int(time.time() * 1_000),
            "expiry_window": 5_000,
        }
        msg = json.dumps(dat, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sig = base58.b58encode(bytes(self.keypair.sign_message(msg))).decode("ascii")
        return {
            "account": str(self.keypair.pubkey()),
            "signature": sig,
            "timestamp": dat["timestamp"],
            "expiry_window": dat["expiry_window"],
            **op_data,
        }

    # MARK: Lifecycle

    async def login(self, *, force: bool = False) -> None:
        return self.http.clear_cookies() if force else None

    async def registered(self) -> bool:
        try:
            await self._call("GET", f"/account?account={self.keypair.pubkey()!s}")
            return True
        except ApiError as e:
            if "account not found" in str(e).lower():
                return False
            raise

    @ttl_cache(60)
    async def _info(self):
        res = await self._call("GET", "/info")
        return res["data"]

    @ttl_cache(3600)
    async def get_symbols(self) -> list[str]:
        items = await self._info()
        items = sorted(items, key=lambda x: int(x.get("max_leverage", 0)), reverse=True)
        return [x["symbol"] for x in items]

    async def is_symbol_tradeable(self, symbol: str, at: datetime, reduce_only=False) -> bool:
        return True

    @ttl_cache(5)
    async def _order_book(self, symbol: str, agg_level=1):
        res = await self._call("GET", f"/book?symbol={symbol}&agg_level={agg_level}")
        bids = [OrderBookItem(**x) for x in res["data"]["l"][0]]
        asks = [OrderBookItem(**x) for x in res["data"]["l"][1]]
        return bids, asks

    async def get_bbo(self, symbol: str) -> tuple[Decimal, Decimal]:
        bids, asks = await self._order_book(symbol)
        return bids[0].price, asks[0].price

    async def get_order_book(self, symbol: str) -> OrderBook:
        bids, asks = await self._order_book(symbol)
        return OrderBook.build(
            bids=[(x.price, x.amount) for x in bids[:5]],
            asks=[(x.price, x.amount) for x in asks[:5]],
        )

    async def get_price(self, symbol: str) -> Decimal:
        bid, ask = await self.get_bbo(symbol)
        return (bid + ask) / 2

    async def get_lot_size(self, symbol: str) -> Decimal:
        items = await self._info()
        item = utils.first([x for x in items if x["symbol"] == symbol])
        assert item is not None, f"Unknown symbol: {symbol}"
        return Decimal(item["lot_size"])

    async def get_tick_size(self, symbol: str) -> Decimal:
        items = await self._info()
        item = utils.first([x for x in items if x["symbol"] == symbol])
        assert item is not None, f"Unknown symbol: {symbol}"
        return Decimal(item["tick_size"])

    async def get_min_trade_usd(self, symbol: str) -> Decimal:
        return Decimal(10)  # TODO: derive from API

    @ttl_cache(5)
    async def balance(self) -> Decimal:
        res = await self._call("GET", f"/account?account={self.keypair.pubkey()}")
        res = PacificaAccount(**res["data"])
        return res.balance

    # MARK: Leverage

    async def get_leverage(self, symbol: str) -> int | None:
        return None  # todo:

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        dat = {"symbol": symbol, "leverage": leverage}
        msg = self._sign("update_leverage", dat)
        await self._call("POST", "/account/leverage", json=msg)

    # MARK: Positions

    async def positions(self) -> list[Position]:
        res = await self._call("GET", f"/positions?account={self.keypair.pubkey()}")
        raw = [PacificaPosition(**x) for x in res["data"]]
        return [
            Position(
                id=f"{p.symbol}_{p.side}",
                symbol=p.symbol,
                side=p.side,
                size=abs(p.amount),
                entry_price=p.entry_price,
            )
            for p in raw
            if p.amount != 0
        ]

    async def close_position(self, position: Position) -> bool:
        if position.size == 0:
            return True
        close_side: Side = "ask" if position.side == "bid" else "bid"
        await self.market_order(position.symbol, close_side, position.size, reduce_only=True)
        return True

    async def close_all_positions(self) -> int:
        res = await self._call("GET", f"/positions?account={self.keypair.pubkey()}")
        raw = [PacificaPosition(**x) for x in res["data"]]
        closed = 0
        for p in raw:
            if p.amount != 0:
                close_side: Side = "ask" if p.side == "bid" else "bid"
                await self.market_order(p.symbol, close_side, abs(p.amount), reduce_only=True)
                closed += 1
        return closed

    # MARK: Orders

    async def get_order(self, order_id: str) -> Order | None:
        try:
            res = await self._call("GET", f"/orders/history_by_id?order_id={order_id}")
            raw = PacificaOrder(**res["data"][0])
            return Order(
                id=str(raw.order_id),
                symbol=raw.symbol,
                side=raw.side,
                size=raw.initial_amount,
                filled=raw.filled_amount,
                price=raw.price,
                status=to_domain_status(raw.status),
                reduce_only=raw.reduce_only,
            )
        except Exception:
            return None

    async def market_order(self, symbol: str, side: Side, qty: Decimal, reduce_only=False) -> Order:
        lot_size = await self.get_lot_size(symbol)
        amount = utils.round_to_tick_size(qty, lot_size)

        dat = {
            "symbol": symbol,
            "amount": str(amount),
            "side": side,
            "slippage_percent": str(DEFAULT_SLIPPAGE),
            "reduce_only": reduce_only,
        }
        msg = self._sign("create_market_order", dat)
        res = await self._call("POST", "/orders/create_market", json=msg)
        order_id = cast(int, res["data"]["order_id"])

        order = await self.get_order(str(order_id))
        if order is None:
            raise ApiError(f"Order {order_id} not found")
        return order

    async def limit_order(
        self, symbol: str, side: Side, qty: Decimal, price: Decimal, reduce_only=False
    ) -> Order:
        tick_size = await self.get_tick_size(symbol)
        lot_size = await self.get_lot_size(symbol)
        price = utils.round_to_tick_size(price, tick_size)
        amount = utils.round_to_tick_size(qty, lot_size)

        dat = {
            "symbol": symbol,
            "amount": str(amount),
            "price": str(price),
            "side": side,
            "tif": "GTC",
            "reduce_only": reduce_only,
        }
        msg = self._sign("create_order", dat)
        res = await self._call("POST", "/orders/create", json=msg)
        order_id = cast(int, res["data"]["order_id"])

        order = await self.get_order(str(order_id))
        if order is None:
            raise ApiError(f"Order {order_id} not found")
        return order

    async def cancel_order(self, order: Order) -> bool:
        try:
            dat = {"order_id": int(order.id), "symbol": order.symbol}
            msg = self._sign("cancel_order", dat)
            await self._call("POST", "/orders/cancel", json=msg)
            return True
        except Exception:
            return False

    async def cancel_all_orders(self) -> int:
        res = await self._call("GET", f"/orders?account={self.keypair.pubkey()}")
        if not res["data"]:
            return 0

        dat = {"all_symbols": True, "exclude_reduce_only": False}
        msg = self._sign("cancel_all_orders", dat)
        res = await self._call("POST", "/orders/cancel_all", json=msg)
        return cast(int, res["data"]["cancelled_count"])

    # MARK: Withdrawals

    @ttl_cache(3600)
    async def _withdrawal_asset(self) -> PacificaBridgeAsset:
        res = await self._call("GET", "/spot_assets/bridge/parameters/USDC")
        asset = PacificaBridgeAsset.model_validate(res["data"])
        if asset.symbol != "USDC" or not asset.mint:
            raise ApiError("Unexpected Pacifica USDC bridge metadata")
        return asset

    async def withdrawal_info(self) -> WithdrawalInfo:
        asset = await self._withdrawal_asset()
        assert asset.mint is not None
        token = SolanaToken(asset.symbol, asset.mint, asset.decimals)
        try:
            res = await self._call("GET", f"/account?account={self.address}")
        except ApiError as e:
            if "account not found" not in str(e).lower():
                raise
            return WithdrawalInfo(
                "Pacifica",
                SOLANA,
                token,
                Decimal(0),
                Decimal(0),
                unavailable="not registered",
                fee=asset.withdrawal_fee,
                fee_included=True,
            )

        account = PacificaWithdrawalAccount.model_validate(res["data"])
        daily_room = account.effective_daily_withdraw_limit_usd - account.daily_withdraw_amount_usd
        return WithdrawalInfo(
            "Pacifica",
            SOLANA,
            token,
            account.balance,
            min(account.available_to_withdraw, daily_room),
            unavailable=_withdrawal_blocker(account),
            fee=asset.withdrawal_fee,
            fee_included=True,
        )

    async def _wait_for_withdrawal(self, batch_nonce: int) -> str:
        deadline = time.monotonic() + WITHDRAWAL_TIMEOUT_SEC
        while time.monotonic() < deadline:
            try:
                res = await self._call(
                    "GET",
                    "/account/withdraw/history",
                    params={"account": self.address, "limit": 20},
                )
            except REQUEST_ERRORS as e:
                logger.warning(f"Pacifica withdrawal {batch_nonce} status unavailable: {e}")
                res = {"data": []}
            items = [PacificaWithdrawal.model_validate(x) for x in res["data"]]
            item = utils.first([x for x in items if x.batch_nonce == batch_nonce])
            if item and item.transaction_id:
                return item.transaction_id

            await asyncio.sleep(WITHDRAWAL_POLL_DELAY)

        raise ApiError(f"Pacifica withdrawal batch {batch_nonce} not sent in time")

    async def withdraw(self, amount: Decimal) -> str:
        info = await self.withdrawal_info()
        symbol = info.token.symbol
        amount = withdrawal_amount(amount, info.token.decimals)
        logger.info(f"Withdraw {amount:,.2f} {symbol}")
        if info.unavailable:
            raise ApiError(f"Withdrawal blocked: {info.unavailable}")
        safe_amount = withdrawal_limit(info.balance, info.available, fee_included=True)
        if amount > safe_amount:
            raise ApiError(f"Withdrawal exceeds safe {symbol} amount: {safe_amount} < {amount}")
        if amount <= info.fee:
            raise ApiError(f"Withdrawal must exceed the {info.fee} {symbol} fee")

        # A Solana account omits destination_chain and is paid to its own address on Solana.
        msg = self._sign("withdraw", {"amount": format(amount, "f")})
        res = await self._call("POST", "/account/withdraw", json=msg, retry=False)
        result = PacificaWithdrawalResult.model_validate(res["data"])
        logger.info(
            f"Withdrawal requested: batch {result.batch_nonce}, fee {result.fee_amount:,.2f} "
            f"{symbol}; waiting for the transaction"
        )
        tx_id = await self._wait_for_withdrawal(result.batch_nonce)
        logger.success(f"Withdrawal sent: {SOLSCAN_URL}/tx/{tx_id}")
        return tx_id

    # MARK: Stats

    async def trades(self, since: datetime | None = None) -> list[PacificaTrade]:
        has_more, cursor = True, None
        items: dict[int, PacificaTrade] = {}

        while has_more:
            url = f"/positions/history?account={self.keypair.pubkey()}&limit=1000"
            url = url + f"&cursor={cursor}" if cursor else url
            res = await self._call("GET", url)
            has_more = res["has_more"]
            cursor = res.get("next_cursor")

            for t in res["data"]:
                t = PacificaTrade(**t)
                if since and t.created_at < since:
                    has_more = False
                    break
                items[t.trade_id] = t

        return sorted(items.values(), key=lambda x: x.created_at)

    @retry()
    async def points(self):
        msg = self._sign("get_points", {})
        res = await self._call("POST", "/account/points/history", json=msg)
        items = [PacificaPoint(**x) for x in res["data"]]
        for x in items:
            x.start_window -= timedelta(seconds=1)
        return items

    @retry()
    async def points_total(self):
        msg = self._sign("get_points", {})
        res = await self._call("POST", "/account/points", json=msg)
        return PointsInfo(**res["data"])

    async def total_volume(self):
        res = await self._call("GET", f"/portfolio/volume?account={self.keypair.pubkey()}")
        return Decimal(res["data"]["volume_all_time"])

    async def portfolio(self):
        res = await self._call("GET", f"/portfolio?account={self.keypair.pubkey()}&time_range=all")
        res = res["data"][-1]
        return Decimal(res["pnl"])

    async def profile(self) -> ProfileInfo:
        pts, vol = await asyncio.gather(self.points_total(), self.total_volume())
        bal, pnl = await asyncio.gather(self.balance(), self.portfolio())
        return ProfileInfo(
            addr=utils.short_addr(str(self.keypair.pubkey()), 4, 4),
            balance=bal,
            volume=vol,
            pnl=pnl,
            points=pts.points,
        )
