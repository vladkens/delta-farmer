# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | If it compiles, ship it
import asyncio
import json
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Self

from eth_account.messages import encode_defunct, encode_typed_data
from pydantic import AliasPath, BaseModel, ConfigDict, Field

from lib import utils
from lib.decorators import bind_log_context, locked, retry, retry_on, ttl_cache
from lib.evm import (
    ARBITRUM,
    get_evm_balances,
    to_token_units,
)
from lib.http import ApiError, AsyncHttp, HttpMethod
from lib.logger import logger
from lib.models import AccountConfig
from lib.unwaf_cf import USER_AGENT, ensure_cf_clearance, solve_managed_cf_clearance
from strategy import (
    Order,
    OrderBook,
    OrderStatus,
    Position,
    ProfileInfo,
    Side,
    TradingClient,
)
from strategy.deposit import (
    DEPOSIT_CREDIT_TIMEOUT_SEC,
    DEPOSIT_POLL_DELAY,
    DepositAsset,
    DepositBalances,
    deposit_amount,
)
from strategy.execution import EntryQuality
from strategy.withdrawal import (
    WithdrawalInfo,
    withdrawal_amount,
    withdrawal_limit,
)

API_URL = "https://omni.variational.io/api"
APP_URL = "https://omni.variational.io"

USDC = ARBITRUM.stables["USDC"]
OMNI_DEPOSIT_ASSET = DepositAsset("Omni", ARBITRUM, USDC)
PERMIT_LIFETIME_SEC = 300
PERMIT_CLOCK_SKEW_SEC = 60
USDC_PERMIT_FIELDS = (
    ("owner", "address"),
    ("spender", "address"),
    ("value", "uint256"),
    ("nonce", "uint256"),
    ("deadline", "uint256"),
)

_PAGINATION_DELAY = 1.0
# Season was announced on Dec 17, but Omni UI labels week 1 as starting 6 days earlier.
_POINTS_GENESIS = datetime(2025, 12, 17 - 6, tzinfo=UTC)


class CloudflareClearanceUpdated(Exception):
    """Cloudflare clearance was refreshed instead of replaying a request."""


def _volume_field_total(value: Any) -> Decimal:
    if isinstance(value, dict):
        value = value.get("total") or value.get("current")
    return Decimal(str(value or "0"))


class IndicativeQuote(BaseModel):
    quote_id: str
    mark_price: Decimal
    index_price: Decimal
    bid: Decimal
    ask: Decimal
    qty: Decimal
    qty_tick: Decimal = Field(validation_alias=AliasPath("qty_limits", "bid", "min_qty_tick"))


class PointsInfo(BaseModel):
    total_points: Decimal
    rank: int | None = None


class OmniProfileInfo(ProfileInfo):
    referral_boost: Decimal = Decimal(0)


class OmniTradingSession(BaseModel):
    open: datetime
    close: datetime


class OmniSupportedAsset(BaseModel):
    asset: str
    has_perp: bool = False
    instrument_type: str | None = None
    asset_class: str | None = None
    is_close_only_mode: bool = False
    trading_sessions: list[OmniTradingSession] = []  # empty: trades around the clock


class OmniOrder(BaseModel):
    id: str = Field(validation_alias="rfq_id")
    created_at: datetime
    market: str = Field(validation_alias=AliasPath("instrument", "underlying"))
    qty: Decimal
    side: str
    status: str
    is_reduce_only: bool
    limit_price: Decimal | None
    price: Decimal | None = None  # execution price (present when cleared)


class OmniTransfer(BaseModel):
    id: str
    status: str
    confirmed_by_transaction_id: str | None = Field(
        default=None,
        pattern=r"^0x[0-9a-fA-F]{64}$",
    )


class OmniPosition(BaseModel):
    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)
    symbol: str = Field(validation_alias=AliasPath("position_info", "instrument", "underlying"))
    qty: Decimal = Field(validation_alias=AliasPath("position_info", "qty"))
    entry_price: Decimal = Field(validation_alias=AliasPath("position_info", "avg_entry_price"))


class OmniPoint(BaseModel):
    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)
    start_window: datetime
    total_points: Decimal


class OmniLeaderboardSelf(BaseModel):
    pnl: Decimal = Decimal(0)
    place: int | None = None


class OmniCompetitionUser(BaseModel):
    leaderboard_name: str | None = None
    volume_total: Decimal | None = None
    volume_rank: int | None = None
    pnl_total: Decimal | None = None
    pnl_rank: int | None = None
    roi_total: Decimal | None = None
    roi_rank: int | None = None


class OmniCompetitionStatus(BaseModel):
    start_time: datetime
    end_time: datetime
    volume_threshold: Decimal
    ongoing: bool
    user: OmniCompetitionUser | None = None


class OmniTermsStatus(BaseModel):
    required: bool
    signed_at: datetime | None


# SHA-256 of the displayed statements and signed paragraph from Omni's VAR registration.
VAR_TERMS_HASH = "4d3f6ba3349e27b2b46718882c0214a4a38bc091ad8fbccd2b9630b879c375db"


def validate_auto_sign(address: str, statements: list[str], message: str, nonce: str) -> None:
    lines = message.split("\n")
    if not (
        len(lines) == 13
        and lines[:3]
        == ["omni.variational.io wants you to sign in with your Ethereum account:", address, ""]
        and utils.sha256("\n".join([*statements, lines[3]])) == VAR_TERMS_HASH
        and lines[4:9]
        == [
            "",
            f"URI: {API_URL}/var_tos/accept",
            "Version: 1",
            "Chain ID: 42161",
            f"Nonce: {nonce}",
        ]
        and re.fullmatch(r"[a-zA-Z0-9]+", nonce)
        and all(
            re.fullmatch(rf"{label}: [0-9T:Z.+-]+", line)
            for label, line in zip(
                ("Issued At", "Expiration Time", "Not Before"), lines[9:12], strict=True
            )
        )
        and re.fullmatch(r"Request ID: [a-fA-F0-9-]+", lines[12])
    ):
        raise ApiError("VAR terms or message changed. Review manually without --auto-sign-after")


def parse_terms_acknowledgement(source: str) -> list[str]:
    # The registration section ends the terms array in Omni's Svelte layout.
    error = "Cannot read the complete VAR acknowledgement from Omni"
    marker = 'text:"Register for the VAR Airdrop Program"},{text:'
    if source.count(marker) != 1:
        raise ApiError(error)

    decoder = json.JSONDecoder()
    pos = source.index(marker) + len(marker)
    statements = []
    try:
        intro, pos = decoder.raw_decode(source, pos)
        links = re.compile(r",links:[\w$]+}").match(source, pos)
        if not links or not isinstance(intro, str) or "VAR Airdrop Program" not in intro:
            raise ApiError(error)
        pos = links.end()
        bullet = ",{bullet:!0,text:"
        while source.startswith(bullet, pos):
            text, pos = decoder.raw_decode(source, pos + len(bullet))
            if not isinstance(text, str) or not text.strip() or not text.isprintable():
                raise ApiError(error)
            statements.append(text)
            if not source.startswith("}", pos):
                raise ApiError(error)
            pos += 1
    except json.JSONDecodeError as e:
        raise ApiError(error) from e

    if not statements or not source.startswith("];", pos):
        raise ApiError(error)
    return statements


class OmniSettlementPool(BaseModel):
    id: str
    pool_address: str


class OmniMetadataConfig(BaseModel):
    transfer_fee: Decimal = Field(ge=0, allow_inf_nan=False)


class OmniPoolDetails(BaseModel):
    balance: Decimal = Field(allow_inf_nan=False)
    max_withdrawable_amount: Decimal = Field(ge=0, allow_inf_nan=False)
    withdrawal_fee: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)

    @classmethod
    def from_api(cls, res: dict[str, Any], config: dict[str, Any]) -> Self:
        fee = OmniMetadataConfig.model_validate(config).transfer_fee
        return cls.model_validate({**res, "withdrawal_fee": fee})


def _int_value(value: Any) -> int:
    return int(value, 0) if isinstance(value, str) else int(value)


# MARK: Client


@bind_log_context
class OmniClient:
    exchange = "omni"

    @classmethod
    def __type_check(cls) -> type[TradingClient]:
        return OmniClient

    @classmethod
    def to_week_label(cls, dt: datetime) -> str:
        return utils.to_period_week(dt, genesis=_POINTS_GENESIS)

    @classmethod
    def from_config(cls, cfg: AccountConfig) -> Self:
        return cls(name=cfg.name, privkey=cfg.privkey.get_secret_value(), proxy=cfg.proxy)

    def __init__(self, name: str, privkey: str, proxy: str | None = None):
        self.account = utils.parse_eth_key(privkey, name)
        self.address = self.account.address
        self.name = name
        self.proxy = proxy
        self.http = AsyncHttp(
            baseurl=API_URL,
            headers={
                "User-Agent": USER_AGENT,
                "Origin": APP_URL,
                "Referer": f"{APP_URL}/",
                "vr-connected-address": self.address,
            },
            proxy=proxy,
            cookies_file=f".cache/omni_{utils.short_addr(self.address)}_http.pkl",
        )

    async def _request(
        self, method: HttpMethod, url: str, *, replay_after_cf: bool = True, **kwargs
    ):
        rep = await self.http.request(method, url, **kwargs)
        is_cf_challenge = rep.status_code in {403, 429, 503} and (
            ">Just a moment...<" in rep.text or "/cdn-cgi/challenge-platform/" in rep.text
        )
        if not is_cf_challenge:
            return rep

        target_url = (
            url if url.startswith(("http://", "https://")) else f"{API_URL}/{url.lstrip('/')}"
        )
        if "cType: 'managed'" in rep.text:
            logger.debug(f"Cloudflare Managed Challenge {method}; requesting cf_clearance: {url}")
            await solve_managed_cf_clearance(self.http, target_url, proxy=self.proxy)
        else:
            logger.debug(f"Cloudflare JSD challenged {method}; refreshing cf_clearance: {url}")
            if not await ensure_cf_clearance(self.http, target_url, force=True):
                return rep

        if not replay_after_cf:
            raise CloudflareClearanceUpdated(
                "Cloudflare clearance ready; restarting login with fresh signing data"
            )

        return await self.http.request(method, url, **kwargs)

    async def _prepare_login(self) -> None:
        rep = await self._request("GET", f"{APP_URL}/portfolio?tab=positions")  # app access
        assert rep.ok, f"Login preparation failed: {rep.status_code} {rep.text[:200]}"

        rep = await self._request("GET", "/banner")  # api access
        assert rep.ok, f"Login preparation failed: {rep.status_code} {rep.text[:200]}"

    @retry(max_attempts=3, delay=2.0)  # bypass cloudflare
    async def registered(self) -> bool:
        rep = await self._request("GET", f"/auth/company/{self.address}")
        rep.raise_for_status()
        res = rep.json()
        return res["settlement_pool"] is not None

    @retry_on(CloudflareClearanceUpdated, retries=1)
    async def _login(self) -> None:
        await self._prepare_login()
        pld = {"address": self.address}
        rep = await self._request("POST", "/auth/v2/generate_signing_data", json=pld)
        try:
            res = rep.json() if rep.ok else {}
        except ValueError:
            res = {}

        message, nonce = res.get("message", ""), res.get("nonce")
        if not message.startswith("omni.variational.io wants you to") or not nonce:
            raise ApiError("Unexpected signing data", rep)

        msg = encode_defunct(text=message)
        sig = self.account.sign_message(msg).signature.hex().replace("0x", "")

        pld = {"address": self.address, "signed_message": sig, "nonce": nonce}
        rep = await self._request("POST", "/auth/login", json=pld, replay_after_cf=False)
        if not rep.ok or "vr-token" not in self.http.session.cookies:
            raise ApiError("Login failed", rep)

    def _clear_auth(self) -> None:
        self.http.session.cookies.pop("vr-token", None)

    async def _check_auth(self) -> bool:
        self.http.load_cookies()
        if "vr-token" not in self.http.session.cookies:
            return False
        rep = await self._request("GET", "/portfolio?compute_margin=true")
        if rep.status_code == 401:
            return False
        if not rep.ok:
            raise ApiError("Auth check failed", rep)
        return True

    @locked
    async def login(self, *, force: bool = False) -> None:
        self.http.clear_cookies() if force else None
        if force or not await self._check_auth():
            self._clear_auth()
            await self._login()

    async def _call(self, method: HttpMethod, path: str, **kwargs):
        self.http.load_cookies()
        if "vr-token" not in self.http.session.cookies:
            await self.login()
        rejected_token = self.http.session.cookies.get("vr-token")
        rep = await self._request(method, path, **kwargs)
        if rep.status_code == 401:
            if self.http.session.cookies.get("vr-token") == rejected_token:
                self._clear_auth()
            await self.login()
            rep = await self._request(method, path, **kwargs)
        if not rep.ok:
            raise ApiError("API error", rep)
        return rep.json()

    # MARK: Account

    @ttl_cache(5)
    async def balance(self) -> Decimal:
        res = await self._call("GET", "/portfolio?compute_margin=true")
        return Decimal(res["balance"])

    async def settlement_pool(self) -> OmniSettlementPool:
        res = await self._call("GET", "/settlement_pools/existing")
        return OmniSettlementPool(**res)

    async def pool_details(self) -> OmniPoolDetails:
        res, config = await asyncio.gather(
            self._call("GET", "/settlement_pools/details"),
            self._call("GET", "/metadata/config"),
        )
        return OmniPoolDetails.from_api(res, config)

    async def deposit_balance(self) -> Decimal:
        res = await self._call("GET", "/settlement_pools/details")
        return Decimal(res["balance"])

    async def deposit_asset(self) -> DepositAsset:
        return OMNI_DEPOSIT_ASSET

    async def deposit_balances(self) -> DepositBalances:
        if not await self.registered():
            return DepositBalances(Decimal(0), Decimal(0), unavailable="not registered")

        balance, wallet_balances = await asyncio.gather(
            self.deposit_balance(),
            get_evm_balances(
                ARBITRUM,
                self.address,
                (USDC, ARBITRUM.native_token),
                self.proxy,
            ),
        )
        return DepositBalances(
            balance,
            wallet_balances[USDC],
            wallet_balances[ARBITRUM.native_token],
        )

    async def wallet_usdc_balance(self) -> Decimal:
        pld = {"ownerAddress": self.address}
        res = await self._call("POST", "/on_chain/usdc/balance", json=pld)
        try:
            return Decimal(_int_value(res)).scaleb(-USDC.decimals)
        except (TypeError, ValueError):
            raise ApiError("Invalid Omni USDC balance") from None

    async def _usdc_allowance(self, spender: str) -> int:
        pld = {"owner": self.address, "spender": spender}
        res = await self._call("POST", "/on_chain/usdc/allowance", json=pld)
        try:
            return _int_value(res)
        except (TypeError, ValueError):
            raise ApiError("Invalid Omni USDC allowance") from None

    def _validate_permit(self, permit: dict, pool: OmniSettlementPool, amount: Decimal) -> None:
        try:
            domain = permit["domain"]
            message = permit["message"]
            primary_type = permit["primaryType"]
            chain_id = _int_value(domain["chainId"])
            contract = domain["verifyingContract"].lower()
            owner = message["owner"].lower()
            spender = message["spender"].lower()
            value = _int_value(message["value"])
            deadline = _int_value(message["deadline"])
            fields = tuple((item["name"], item["type"]) for item in permit["types"]["Permit"])
            expected_value = to_token_units(amount, USDC)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ApiError("Unexpected Omni USDC permit: invalid payload") from None

        if primary_type != "Permit":
            raise ApiError("Unexpected Omni USDC permit: primary type")
        if chain_id != ARBITRUM.chain_id:
            raise ApiError("Unexpected Omni USDC permit: chain")
        if contract != USDC.address.lower():
            raise ApiError("Unexpected Omni USDC permit: contract")
        if owner != self.address.lower():
            raise ApiError("Unexpected Omni USDC permit: owner")
        if spender != pool.pool_address.lower():
            raise ApiError("Unexpected Omni USDC permit: spender")
        if value != expected_value:
            raise ApiError("Unexpected Omni USDC permit: amount")
        if fields != USDC_PERMIT_FIELDS:
            raise ApiError("Unexpected Omni USDC permit: fields")

        now = int(time.time())
        if not now < deadline <= now + PERMIT_LIFETIME_SEC + PERMIT_CLOCK_SKEW_SEC:
            raise ApiError("Unexpected Omni USDC permit: deadline")

    async def ensure_deposit_allowance(
        self,
        pool: OmniSettlementPool,
        amount: Decimal,
    ) -> None:
        units = to_token_units(amount, USDC)
        if await self._usdc_allowance(pool.pool_address) >= units:
            return

        amount = Decimal(units).scaleb(-USDC.decimals)
        pld = {
            "allowance": {"type": "decimal", "value": format(amount, "f")},
            "pool_address": pool.pool_address,
            "seconds_until_expiry": PERMIT_LIFETIME_SEC,
        }
        permit = await self._call("POST", "/on_chain/permit/template", json=pld)
        self._validate_permit(permit, pool, amount)
        signature = self.account.sign_message(encode_typed_data(full_message=permit)).signature
        pld = {"message": permit, "signature": "0x" + bytes(signature).hex()}
        res = await self._call(
            "POST",
            "/on_chain/permit",
            json=pld,
            replay_after_cf=False,
            retry=False,
        )
        if res is not True:
            raise ApiError("Omni USDC permit failed")

    async def create_deposit(self, pool: OmniSettlementPool, amount: Decimal) -> str:
        return await self._create_transfer(pool, amount, "deposit")

    async def _create_transfer(
        self,
        pool: OmniSettlementPool,
        amount: Decimal,
        transfer_type: Literal["deposit", "withdrawal"],
    ) -> str:
        units = to_token_units(amount, USDC)
        amount = Decimal(units).scaleb(-USDC.decimals)
        pld = {
            "asset": USDC.symbol,
            "qty": format(amount, "f"),
            "target_pool_location": pool.id,
            "transfer_type": transfer_type,
        }
        res = await self._call(
            "POST",
            "/transfers/insert_pending_transfer",
            json=pld,
            replay_after_cf=False,
            retry=False,
        )
        transfer_id = res.get("id") if isinstance(res, dict) else None
        if not isinstance(transfer_id, str) or not transfer_id:
            raise ApiError(f"Invalid Omni {transfer_type} response")

        return transfer_id

    async def wait_for_transfer(self, transfer_id: str) -> str:
        deadline = time.monotonic() + DEPOSIT_CREDIT_TIMEOUT_SEC
        pld = {"order_by": "created_at", "order": "desc", "limit": 50, "offset": 0}
        while time.monotonic() < deadline:
            res = await self._call("GET", "/transfers", params=pld)
            item = utils.first(
                [item for item in res.get("result", []) if item.get("id") == transfer_id]
            )
            transfer = OmniTransfer.model_validate(item) if item else None
            if transfer and transfer.status == "confirmed" and transfer.confirmed_by_transaction_id:
                return transfer.confirmed_by_transaction_id
            if transfer and transfer.status in {"cancelled", "failed", "rejected"}:
                raise ApiError(f"Omni transfer {transfer.status}: {transfer_id}")

            await asyncio.sleep(DEPOSIT_POLL_DELAY)

        raise ApiError(f"Omni transfer confirmation timed out: {transfer_id}")

    async def deposit(self, amount: Decimal) -> str:
        amount = deposit_amount(amount, USDC.decimals)
        logger.info(f"Deposit {amount:,.2f} {USDC.symbol}")
        pool = await self.settlement_pool()
        wallet = await self.wallet_usdc_balance()
        if wallet < amount:
            network = ARBITRUM.name.title()
            raise ApiError(f"Insufficient {USDC.symbol} on {network}: {wallet} < {amount}")

        await self.ensure_deposit_allowance(pool, amount)
        transfer_id = await self.create_deposit(pool, amount)
        logger.info(f"Deposit submitted: {transfer_id}; waiting for confirmation")
        tx_hash = await self.wait_for_transfer(transfer_id)
        logger.success(f"Deposit confirmed: {ARBITRUM.tx_url(tx_hash)}")
        return transfer_id

    async def withdrawal_info(self) -> WithdrawalInfo:
        if not await self.registered():
            return WithdrawalInfo(
                "Omni",
                ARBITRUM,
                USDC,
                Decimal(0),
                Decimal(0),
                unavailable="not registered",
            )

        details, blocker = await asyncio.gather(
            self.pool_details(),
            self._withdrawal_blocker(),
        )
        return WithdrawalInfo(
            "Omni",
            ARBITRUM,
            USDC,
            details.balance,
            details.max_withdrawable_amount,
            unavailable=blocker,
            fee=details.withdrawal_fee,
        )

    async def _withdrawal_blocker(self) -> str | None:
        orders, positions = await asyncio.gather(
            self.orders(status="pending"),
            self.positions(),
        )
        if orders and positions:
            return "open positions and orders"
        if positions:
            return "open positions"
        if orders:
            return "open orders"
        return None

    async def withdraw(self, amount: Decimal) -> str:
        amount = withdrawal_amount(amount, USDC.decimals)
        logger.info(f"Withdraw {amount:,.2f} {USDC.symbol}")
        pool, details, blocker = await asyncio.gather(
            self.settlement_pool(),
            self.pool_details(),
            self._withdrawal_blocker(),
        )
        if blocker:
            raise ApiError(f"Withdrawal blocked: {blocker}")
        safe_amount = withdrawal_limit(
            details.balance,
            details.max_withdrawable_amount,
            details.withdrawal_fee,
        )
        if amount > safe_amount:
            raise ApiError(
                f"Withdrawal exceeds safe {USDC.symbol} amount: {safe_amount} < {amount}"
            )

        transfer_id = await self._create_transfer(pool, amount, "withdrawal")
        logger.info(f"Withdrawal submitted: {transfer_id}; waiting for confirmation")
        tx_hash = await self.wait_for_transfer(transfer_id)
        logger.success(f"Withdrawal confirmed: {ARBITRUM.tx_url(tx_hash)}")
        return transfer_id

    @ttl_cache(600)
    async def supported_assets(self) -> dict[str, OmniSupportedAsset]:
        res = await self._call("GET", "/metadata/supported_assets")
        items: dict[str, OmniSupportedAsset] = {}
        for asset, variants in res.items():
            if not variants:
                continue
            item = OmniSupportedAsset(**variants[0])
            items[asset] = item
        return items

    async def _instrument(self, symbol: str) -> dict[str, Any]:
        assets = await self.supported_assets()
        asset = assets.get(symbol)
        instrument_type = (
            asset.instrument_type if asset and asset.instrument_type else "perpetual_future"
        )
        instrument = {
            "underlying": symbol,
            "settlement_asset": "USDC",
            "instrument_type": instrument_type,
        }
        if instrument_type == "swap":
            instrument["funding_interval_s"] = 0
        elif instrument_type == "perpetual_future":
            instrument["funding_interval_s"] = 3600
        if asset and asset.asset_class:
            instrument["kind"] = asset.asset_class
        return instrument

    async def get_symbols(self) -> list[str]:
        assets = await self.supported_assets()
        return [asset.asset for asset in assets.values() if asset.has_perp]

    async def is_symbol_tradeable(self, symbol: str, at: datetime, reduce_only=False) -> bool:
        assets = await self.supported_assets()
        asset = assets.get(symbol)
        if asset is None or not asset.has_perp:
            return False
        if asset.trading_sessions and not any(
            s.open <= at < s.close for s in asset.trading_sessions
        ):
            return False
        return reduce_only or not asset.is_close_only_mode

    async def _quote(self, asset: str, qty: Decimal | int | float) -> IndicativeQuote:
        pld = {
            "instrument": await self._instrument(asset),
            "qty": str(qty),
        }
        res = await self._call("POST", "/quotes/indicative", json=pld)
        return IndicativeQuote(**res)

    async def get_bbo(self, symbol: str) -> tuple[Decimal, Decimal]:
        q = await self._quote(symbol, 1)
        return q.bid, q.ask

    @ttl_cache(5)
    async def get_order_book(self, symbol: str) -> OrderBook:
        lot = await self.get_lot_size(symbol)
        steps = [lot, lot * 2, lot * 5, lot * 10, lot * 20]
        quotes = await asyncio.gather(*[self._quote(symbol, qty) for qty in steps])

        # Omni does not expose native L2 depth in this client. Build a synthetic book
        # from indicative quotes so downstream code can reason about price deterioration.
        bids = [(q.bid, q.qty) for q in quotes]
        asks = [(q.ask, q.qty) for q in quotes]
        return OrderBook.build(bids=bids, asks=asks)

    async def estimate_entry_quality(
        self, symbol: str, legs: Sequence[tuple[Side, Decimal]]
    ) -> EntryQuality:
        bid_qty = sum((qty for side, qty in legs if side == "bid"), Decimal(0))
        ask_qty = sum((qty for side, qty in legs if side == "ask"), Decimal(0))
        quote_qty = max(bid_qty, ask_qty)
        if quote_qty <= 0:
            return EntryQuality(None, None, None)

        quote = await self._quote(symbol, quote_qty)
        avg_bid_price = quote.ask if bid_qty else None
        avg_ask_price = quote.bid if ask_qty else None
        entry_spread_pct = (
            abs(avg_ask_price - avg_bid_price) / avg_ask_price * 100
            if avg_bid_price is not None and avg_ask_price is not None and avg_ask_price > 0
            else None
        )
        return EntryQuality(
            avg_bid_price=avg_bid_price,
            avg_ask_price=avg_ask_price,
            entry_spread_pct=entry_spread_pct,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
            bid_depth=quote.qty,
            ask_depth=quote.qty,
        )

    async def get_price(self, symbol: str) -> Decimal:
        return (await self._quote(symbol, 1)).mark_price

    async def get_lot_size(self, symbol: str) -> Decimal:
        return (await self._quote(symbol, 1)).qty_tick

    async def get_tick_size(self, symbol: str) -> Decimal:
        return Decimal("0.01")

    async def get_min_trade_usd(self, symbol: str) -> Decimal:
        return Decimal(10)  # TODO: derive from API

    # MARK: Leverage

    async def get_leverage(self, symbol: str) -> int:
        res = await self._call("POST", "/settlement_pools/leverage", json={"assets": [symbol]})
        return int(res[symbol]["current"])

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        assert 1 <= leverage <= 50, "Leverage must be between 1 and 50"
        dat = {"leverage": leverage, "asset": symbol}
        res = await self._call("POST", "/settlement_pools/set_leverage", json=dat)
        assert int(res["current"]) == leverage

    # MARK: Orders

    @staticmethod
    def _load_order(item: dict) -> Order:
        order = OmniOrder(**item)
        status_map = {
            "filled": OrderStatus.FILLED,
            "cleared": OrderStatus.FILLED,
            "pending": OrderStatus.OPEN,
        }
        status = status_map.get(order.status, OrderStatus.CANCELED)
        return Order(
            id=order.id,
            symbol=order.market,
            side="bid" if order.side == "buy" else "ask",
            size=order.qty,
            filled=order.qty if status == OrderStatus.FILLED else Decimal(0),
            price=order.price or order.limit_price,
            status=status,
            reduce_only=order.is_reduce_only,
        )

    async def orders(self, status: str | None = None) -> list[Order]:
        pld = {"order_by": "created_at", "order": "desc", "limit": 20, "offset": 0}
        if status is not None:
            pld["status"] = status

        orders = []
        while True:
            res = await self._call("GET", "/orders/v2", params=pld)
            orders.extend(self._load_order(item) for item in res.get("result", []))
            if not res.get("pagination", {}).get("next_page"):
                return orders
            pld["offset"] += pld["limit"]
            await asyncio.sleep(_PAGINATION_DELAY)

    async def get_order(self, order_id: str) -> Order | None:
        pld = {"order_by": "created_at", "order": "desc", "limit": 20, "offset": 0}
        res = await self._call("GET", "/orders/v2", params=pld)
        item = next((x for x in res.get("result", []) if x.get("rfq_id") == order_id), None)
        return self._load_order(item) if item is not None else None

    async def market_order(self, symbol: str, side: Side, qty: Decimal, reduce_only=False) -> Order:
        signed_qty = qty if side == "bid" else -qty
        quote = await self._quote(symbol, abs(signed_qty))
        pld = {
            "quote_id": quote.quote_id,
            "side": "buy" if side == "bid" else "sell",
            "max_slippage": 0.001 if reduce_only else 0.005,
            "is_reduce_only": reduce_only,
        }
        url = "/quotes/accept" if reduce_only else "/orders/new/market"
        res = await self._call("POST", url, json=pld)
        order_id = res.get("rfq_id", res.get("order_id", ""))
        return Order(
            id=str(order_id),
            symbol=symbol,
            side=side,
            size=qty,
            filled=qty,
            price=None,
            status=OrderStatus.FILLED,
            reduce_only=reduce_only,
        )

    async def limit_order(
        self, symbol: str, side: Side, qty: Decimal, price: Decimal, reduce_only=False
    ) -> Order:
        pld = {
            "order_type": "limit",
            "limit_price": str(price),
            "side": "buy" if side == "bid" else "sell",
            "instrument": await self._instrument(symbol),
            "qty": str(qty),
            "is_auto_resize": False,
            "use_mark_price": False,
            "is_reduce_only": reduce_only,
        }
        res = await self._call("POST", "/orders/new/limit", json=pld)
        return Order(
            id=str(res["rfq_id"]),
            symbol=symbol,
            side=side,
            size=qty,
            filled=Decimal(0),
            price=price,
            status=OrderStatus.OPEN,
            reduce_only=reduce_only,
        )

    async def cancel_order(self, order: Order) -> bool:
        try:
            res = await self._call("POST", "/orders/cancel", json={"rfq_id": order.id})
            logger.debug(f"Cancel order response: {res}")
            return True
        except Exception:
            return False

    async def cancel_all_orders(self) -> int:
        orders = await self.orders(status="pending")
        for order in orders:
            await self._call("POST", "/orders/cancel", json={"rfq_id": order.id})

        return len(orders)

    # MARK: Positions

    async def positions(self) -> list[Position]:
        items = await self._call("GET", "/positions")
        raw = [OmniPosition(**x) for x in items]
        return [
            Position(
                id=p.symbol,
                symbol=p.symbol,
                side="bid" if p.qty > 0 else "ask",
                size=abs(p.qty),
                entry_price=p.entry_price,
            )
            for p in raw
            if p.qty != 0
        ]

    async def close_position(self, position: Position) -> bool:
        if position.size == 0:
            return True
        signed_qty = -position.size if position.side == "bid" else position.size
        quote = await self._quote(position.symbol, abs(signed_qty))
        pld = {
            "quote_id": quote.quote_id,
            "side": "sell" if signed_qty < 0 else "buy",
            "max_slippage": 0.001,
            "is_reduce_only": True,
        }
        await self._call("POST", "/quotes/accept", json=pld)
        return True

    async def close_all_positions(self) -> int:
        items = await self._call("GET", "/positions")
        raw = [OmniPosition(**x) for x in items]
        count = 0
        for p in raw:
            if p.qty != 0:
                quote = await self._quote(p.symbol, abs(p.qty))
                pld = {
                    "quote_id": quote.quote_id,
                    "side": "sell" if p.qty > 0 else "buy",
                    "max_slippage": 0.001,
                    "is_reduce_only": True,
                }
                await self._call("POST", "/quotes/accept", json=pld)
                count += 1
        return count

    # MARK: Stats

    async def fetch_history(self, endpoint: str, since: datetime | None = None) -> list[Any]:
        since = since or datetime(2026, 1, 1, tzinfo=UTC)
        until = datetime.now(tz=UTC).replace(hour=23, minute=59, second=59, microsecond=999000)
        pld = {
            "order_by": "created_at",
            "order": "desc",
            "limit": 20,
            "offset": 0,
            "created_at_gte": since.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "created_at_lte": until.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        items = []
        while True:
            res = await self._call("GET", endpoint, params=pld)
            pagination = res.get("pagination", {})
            if pld["offset"] == 0:
                count = int(pagination.get("object_count", 0))
                pages = (count + pld["limit"] - 1) // pld["limit"]
                if pages > 10:
                    delay = utils.format_duration((pages - 1) * _PAGINATION_DELAY)
                    name = endpoint.strip("/")
                    logger.warning(
                        f"Fetching {count:,} {name} across {pages} pages; "
                        f"pagination delay: ~{delay}"
                    )
            items.extend(res.get("result", []))
            pld["offset"] += pld["limit"]
            if not pagination.get("next_page"):
                break
            await asyncio.sleep(_PAGINATION_DELAY)
        return items

    async def points(self) -> list[OmniPoint]:
        records = await self._call("GET", "/points/history", params={"limit": 20})
        return [OmniPoint(**r) for r in records if Decimal(r["total_points"]) > 0]

    async def points_total(self) -> PointsInfo:
        res = await self._call("GET", "/points/summary")
        return PointsInfo(**res) if res else PointsInfo(total_points=Decimal(0))

    async def _referral_summary(self) -> tuple[Decimal, str | None, Decimal]:
        raw = await self._call("GET", "/referrals/summary")
        res = raw if isinstance(raw, dict) else {}
        vol = _volume_field_total(res.get("own_volume") or res.get("trade_volume"))
        referred_by = res.get("referred_by")
        referred_by = referred_by if isinstance(referred_by, dict) else {}
        ref = referred_by.get("code")
        ref = ref if isinstance(ref, str) and ref else None
        try:
            boost = max(Decimal(str(referred_by.get("points_boost", 1))) - 1, Decimal(0))
        except (InvalidOperation, TypeError, ValueError):
            boost = Decimal(0)
        return vol, ref, boost

    async def total_volume(self) -> tuple[Decimal, str | None]:
        vol, ref, _boost = await self._referral_summary()
        return vol, ref

    async def leaderboard_self(self) -> OmniLeaderboardSelf:
        params = {"limit": 20, "offset": 0, "period": "total", "ranking": "pnl"}
        res = await self._call("GET", "/leaderboard/v2", params=params)
        data = res.get("result", {}).get("self", {})
        return OmniLeaderboardSelf(**data)

    async def competition_status(self) -> OmniCompetitionStatus:
        res = await self._call("GET", "/competition/status")
        return OmniCompetitionStatus(**res)

    async def competition_opt_in(self) -> None:
        await self._call("POST", "/competition/opt_in")

    async def terms_status(self) -> OmniTermsStatus:
        res = await self._call("GET", "/var_tos/status")
        return OmniTermsStatus(**res)

    async def terms_acknowledgement(self) -> list[str]:
        # Follow the public build manifest without executing any JavaScript.
        async def fetch(path: str) -> str:
            rep = await self._request("GET", f"{APP_URL}/{path}", allow_redirects=False)
            if rep.status_code != 200:
                raise ApiError(f"Omni terms page returned HTTP {rep.status_code}")
            return rep.text

        def find(pattern: str, source: str) -> str:
            match = re.search(pattern, source)
            if not match:
                raise ApiError("Cannot locate the VAR terms in the Omni web app")
            return match[1]

        page = await fetch("portfolio?tab=positions")
        entry = find(r"(_app/immutable/entry/app\.[\w-]+\.js)", page)
        app = await fetch(entry)
        chunk = find(r'from"\.\./(chunks/[\w-]+\.js)"', app)
        manifest = await fetch(f"_app/immutable/{chunk}")
        layout = find(r'"/\(app\)/portfolio":\[\d+,\[(\d+)\]\]', manifest)
        node = find(rf"_app/immutable/(nodes/{layout}\.[\w-]+\.js)", manifest)
        return parse_terms_acknowledgement(await fetch(f"_app/immutable/{node}"))

    async def terms_message(self) -> tuple[str, str]:
        """The VAR airdrop message to sign, valid for 5 minutes, and its nonce."""
        res = await self._call("POST", "/var_tos/generate_signing_data")
        message, nonce = res.get("message") or "", res.get("nonce")
        is_terms = message.startswith("omni.variational.io wants you to") and (
            "VAR Airdrop Program Terms and Conditions" in message
        )
        if not is_terms or self.address not in message or not nonce:
            raise ApiError("Unexpected VAR terms signing data")
        return message, nonce

    async def accept_terms(self, message: str, nonce: str) -> None:
        sig = self.account.sign_message(encode_defunct(text=message)).signature
        pld = {"nonce": nonce, "signature": "0x" + bytes(sig).hex()}
        await self._call("POST", "/var_tos/accept", json=pld)

    async def profile(self) -> OmniProfileInfo:
        # Omni have Cloudflare protection, so do it one by one to avoid triggering anti-bot
        bal = await self.balance()
        pts = await self.points_total()
        lb = await self.leaderboard_self()
        vol, ref, boost = await self._referral_summary()

        return OmniProfileInfo(
            addr=utils.short_addr(self.address),
            balance=bal,
            volume=vol,
            pnl=lb.pnl,
            points=pts.total_points,
            ref_code=ref,
            referral_boost=boost,
            rank=lb.place,
        )
