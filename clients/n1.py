# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Built by humans, blamed on AI
import asyncio
import base64
import dataclasses
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Self
from urllib.parse import parse_qsl, urlencode, urlsplit

import base58
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    SECP256K1,
    SECP256R1,
    derive_private_key,
    generate_private_key,
)
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from curl_cffi.requests import errors
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_account.signers.local import LocalAccount
from pydantic import BaseModel

from lib import utils
from lib.decorators import bind_log_context, locked, ttl_cache
from lib.evm import ARBITRUM, to_token_units
from lib.http import ApiError, AsyncHttp, HttpMethod, NotFoundError
from lib.logger import logger
from lib.models import AccountConfig
from strategy import Order, OrderBook, OrderStatus, Position, ProfileInfo, Side, TradingClient
from strategy.withdrawal import WithdrawalInfo, withdrawal_amount, withdrawal_limit

# Nord protobuf schema — action types, field numbers, error codes, FillMode enum:
# https://zo-mainnet.n1.xyz/schema.proto
# All error codes referenced in this file (e.g. 133, 140) are defined in the Error enum there.

NORD_API = "https://zo-mainnet.n1.xyz"
N1_API = "https://api.n1.xyz"
N1_APP = "https://app.n1.xyz"
TURNKEY_API = "https://api.turnkey.com"
TURNKEY_ORG_ID = "497f60f3-57cd-4aec-af39-7415c2fafaab"
UNIFOLD_API = "https://api.unifold.io"
UNIFOLD_KEY = "pk_live_3EftCjeb37bAKK77lnKp5TWJdZ4"  # publishable, from the web app config
# Withdrawals go through the web app's Unifold route: Nord pays USDC to a Unifold intent
# address on Solana, and Unifold delivers USDC to the account's EVM address.
WITHDRAWAL_NETWORK = ARBITRUM
WITHDRAWAL_TOKEN = ARBITRUM.stables["USDC"]
WITHDRAWAL_MIN = Decimal(5)  # web app minimums, in USDC
WITHDRAWAL_MIN_RECEIVED = Decimal(3)
# Nord settles withdrawals to Solana within an hour; Unifold then needs about a minute.
WITHDRAWAL_TIMEOUT_SEC = 2 * 60 * 60
WITHDRAWAL_POLL_DELAY = 30
WITHDRAWAL_FAILED = ("cancelled", "needs_review", "submission_uncertain")
REQUEST_ERRORS = (ApiError, errors.CurlError, errors.RequestsError)
_POINTS_GENESIS = datetime(2026, 2, 3, tzinfo=UTC)  # week 1 start (Tuesday)

# MARK: Protobuf codec (minimal, hand-rolled for Nord actions)


def _vi(n: int) -> bytes:
    """Encode non-negative integer as protobuf varint."""
    if n == 0:
        return b"\x00"
    out = []
    while n:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
    return bytes(out)


def _fv(field: int, val: int) -> bytes:
    return _vi((field << 3) | 0) + _vi(val)


def _fb(field: int, val: bytes) -> bytes:
    return _vi((field << 3) | 2) + _vi(len(val)) + val


def _read_vi(data: bytes, pos: int) -> tuple[int, int]:
    result, shift = 0, 0
    while True:
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            return result, pos


def _parse_fields(data: bytes) -> dict[int, list]:
    """Parse protobuf message into {field_num: [values]}."""
    fields: dict[int, list] = {}
    pos = 0
    while pos < len(data):
        tag, pos = _read_vi(data, pos)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            val, pos = _read_vi(data, pos)
        elif wire == 2:
            length, pos = _read_vi(data, pos)
            val = data[pos : pos + length]
            pos += length
        else:
            break  # unsupported wire type, stop
        fields.setdefault(field, []).append(val)
    return fields


def _read_receipt(data: bytes) -> dict:
    """Decode Receipt from Nord /action response."""
    payload_len, pos = _read_vi(data, 0)
    payload = data[pos : pos + payload_len]

    f = _parse_fields(payload)
    result: dict = {}

    if 1 in f:
        result["action_id"] = f[1][0]
    if 32 in f:
        result["error"] = f[32][0]
        return result
    if 33 in f:  # CreateSessionResult
        sf = _parse_fields(f[33][0])
        result["session_id"] = sf.get(1, [0])[0]
    if 34 in f:  # PlaceOrderResult
        result["place_result"] = _parse_place_result(f[34][0])
    if 35 in f:  # CancelOrderResult
        result["cancelled"] = True
    if 39 in f:  # WithdrawResult: amount is net of fee, field 6 holds the destination
        wf = _parse_fields(f[39][0])
        result["withdraw"] = {
            "amount": wf.get(2, [0])[0],
            "balance": wf.get(3, [0])[0],
            "account_id": wf.get(4, [None])[0],
            "fee": wf.get(5, [0])[0],
        }

    return result


def _withdraw_action(
    ts: int, token_id: int, units: int, dest: bytes, user: bytes, symbol: str, decimals: int
) -> bytes:
    """Action with Withdraw (field 10), HEX framing, as the web app sends it."""
    # Withdraw: token_id=1, amount=3, dest_pubkey=4, user_pubkey=6, token_display=7
    display = _fb(1, symbol.encode()) + _fv(2, decimals)
    inner = (_fv(1, token_id) if token_id else b"") + _fv(3, units)
    inner += _fb(4, dest) + _fb(6, user) + _fb(7, display)
    return _fv(1, ts) + _fb(10, inner)


def _parse_place_result(data: bytes) -> dict:
    f = _parse_fields(data)
    result: dict = {"order_id": None, "fills": [], "account_id": None}

    if 1 in f:  # Posted
        pf = _parse_fields(f[1][0])
        result["order_id"] = pf.get(5, [None])[0]
        result["account_id"] = pf.get(6, [None])[0]
        result["posted_side"] = pf.get(1, [0])[0]
        result["posted_price"] = pf.get(3, [0])[0]
        result["posted_size"] = pf.get(4, [0])[0]

    for trade_bytes in f.get(2, []):  # Trade (fill)
        tf = _parse_fields(trade_bytes)
        result["fills"].append(
            {"order_id": tf.get(2, [0])[0], "price": tf.get(4, [0])[0], "size": tf.get(5, [0])[0]}
        )

    return result


# MARK: Turnkey


def _session_proof(method: str, path: str, body: str, ts: str, nonce: str) -> str:
    """Text the session key signs for X-N1-Session-Stamp, as the web app builds it."""
    url = urlsplit(path)
    query = urlencode(sorted(parse_qsl(url.query, keep_blank_values=True)))
    path = url.path + (f"?{query}" if query else "")
    digest = hashlib.sha256(body.encode()).hexdigest()
    return "\n".join(["N1-SESSION-STAMP-V1", method.upper(), path, digest, ts, nonce])


class N1Turnkey:
    def __init__(self, privkey: str, proxy: str | None = None):
        raw = bytes.fromhex(privkey.removeprefix("0x").zfill(64))
        self._evm_account: LocalAccount = Account.from_key(raw)
        secp_key = derive_private_key(int.from_bytes(raw, "big"), SECP256K1())
        self._evm_pubkey_hex = (
            secp_key.public_key().public_bytes(Encoding.X962, PublicFormat.CompressedPoint).hex()
        )

        self._ephem_key = generate_private_key(SECP256R1())
        self._ephem_pubkey_hex = (
            self._ephem_key.public_key()
            .public_bytes(Encoding.X962, PublicFormat.CompressedPoint)
            .hex()
        )
        self._sub_org_id: str | None = None
        self._session_token: str | None = None
        self.user_id: str | None = None

        headers = {"Referer": f"{N1_APP}/", "Origin": N1_APP}
        self._n1_api = AsyncHttp(baseurl=N1_API, headers=headers, proxy=proxy)
        self._api = AsyncHttp(baseurl=TURNKEY_API, headers=headers, proxy=proxy)

    def _stamp_eip191(self, body: str) -> str:
        signed = self._evm_account.sign_message(encode_defunct(text=body))
        stamp = {
            "publicKey": self._evm_pubkey_hex,
            "scheme": "SIGNATURE_SCHEME_TK_API_SECP256K1_EIP191",
            "signature": encode_dss_signature(signed.r, signed.s).hex(),
        }
        return base64.b64encode(json.dumps(stamp, separators=(",", ":")).encode()).decode()

    def _stamp_p256(self, body: bytes) -> str:
        stamp = {
            "publicKey": self._ephem_pubkey_hex,
            "scheme": "SIGNATURE_SCHEME_TK_API_P256",
            "signature": self._ephem_key.sign(body, ECDSA(SHA256())).hex(),
        }
        return base64.b64encode(json.dumps(stamp, separators=(",", ":")).encode()).decode()

    async def _call(self, path: str, body: dict, *, eip191: bool = False) -> dict:
        data = json.dumps(
            {**body, "timestampMs": str(int(time.time() * 1000))}, separators=(",", ":")
        )
        if eip191:
            rep = await self._api.request(
                "POST",
                path,
                data=data,
                headers={"x-stamp": self._stamp_eip191(data), "Content-Type": "application/json"},
            )
        else:
            enc = data.encode()
            rep = await self._api.request(
                "POST",
                path,
                data=enc,
                headers={
                    "x-stamp": self._stamp_p256(enc),
                    "Content-Type": "text/plain;charset=UTF-8",
                    "x-client-version": "@turnkey/core@1.7.0",
                },
            )
        if not rep.ok:
            raise ApiError(f"Turnkey {path} failed", rep)
        return rep.json()

    def _jwt_org_id(self, token: str) -> str:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))["organization_id"]

    @ttl_cache(86400)
    async def login(self) -> str:
        """Authenticate via EVM key and N1 API, then return the Turnkey Solana address."""
        challenge_payload = {
            "sessionPublicKey": self._ephem_pubkey_hex,
            "walletAddress": self._evm_account.address.lower(),
            "network": "ethereum",
        }
        challenge_rep = await self._n1_api.request(
            "POST", "/v1/auth/wallet/challenge", json=challenge_payload
        )
        if not challenge_rep.ok:
            raise ApiError("N1 wallet challenge failed", challenge_rep)

        challenge = challenge_rep.json().get("data")
        if not isinstance(challenge, dict) or not challenge.get("challengeId"):
            raise ApiError("N1 wallet challenge returned invalid data")

        body = json.dumps(
            {
                "parameters": {
                    "publicKey": self._ephem_pubkey_hex,
                    "expirationSeconds": "604800",
                    "invalidateExisting": True,
                },
                "organizationId": TURNKEY_ORG_ID,
                "timestampMs": str(int(time.time() * 1000)),
                "type": "ACTIVITY_TYPE_STAMP_LOGIN",
            },
            separators=(",", ":"),
        )
        stamp = self._stamp_eip191(body)
        payload = {
            "signedRequest": {
                "body": body,
                "stamp": {"stampHeaderName": "X-Stamp", "stampHeaderValue": stamp},
                "url": f"{TURNKEY_API}/public/v1/submit/stamp_login",
            },
            "expectedAddress": self._evm_account.address.lower(),
            "challenge": {
                "challengeId": challenge["challengeId"],
                "nonce": challenge["nonce"],
            },
        }
        rep = await self._n1_api.request("POST", "/v1/auth/wallet/login", json=payload)
        if not rep.ok:
            raise ApiError("N1 wallet login failed", rep)

        rep_data = rep.json()["data"]
        session_token = rep_data["session"]["sessionToken"]
        user = rep_data.get("identifyData", {}).get("user", {})
        self._sub_org_id = user.get("turnkeySuborgId") or self._jwt_org_id(session_token)
        self._session_token = session_token
        self.user_id = user.get("id")

        res = await self._call(
            "/public/v1/query/list_wallet_accounts",
            {
                "organizationId": self._sub_org_id,
                "includeWalletDetails": True,
                "paginationOptions": {"limit": "100"},
            },
        )
        for acc in res.get("accounts", []):
            if acc.get("curve") == "CURVE_ED25519":
                return acc["address"]
        raise ApiError("Turnkey Ed25519 wallet not found")

    def session_headers(self, method: str, path: str, body: str) -> dict[str, str]:
        """Authorization and session proof for an authed api.n1.xyz request."""
        assert self._session_token is not None
        ts, nonce = str(int(time.time() * 1000)), str(uuid.uuid4())
        msg = _session_proof(method, path, body, ts, nonce).encode()
        stamp = {
            "publicKey": self._ephem_pubkey_hex,
            "scheme": "SIGNATURE_SCHEME_TK_API_P256",
            "signature": self._ephem_key.sign(msg, ECDSA(SHA256())).hex(),
        }
        stamp = base64.urlsafe_b64encode(json.dumps(stamp, separators=(",", ":")).encode())
        return {
            "Authorization": f"Bearer {self._session_token}",
            "X-N1-Session-Stamp": stamp.decode().rstrip("="),
            "X-N1-Session-Timestamp": ts,
            "X-N1-Session-Nonce": nonce,
        }

    async def sign_payload(self, payload_hex: str) -> bytes:
        """Sign Nord action payload (hex string) via Turnkey managed Ed25519 key."""
        solana_addr = await self.login()
        assert self._sub_org_id is not None
        res = await self._call(
            "/public/v1/submit/sign_raw_payload",
            {
                "parameters": {
                    "signWith": solana_addr,
                    "payload": payload_hex,
                    "encoding": "PAYLOAD_ENCODING_TEXT_UTF8",
                    "hashFunction": "HASH_FUNCTION_NOT_APPLICABLE",
                },
                "organizationId": self._sub_org_id,
                "type": "ACTIVITY_TYPE_SIGN_RAW_PAYLOAD_V2",
            },
        )
        r = res["activity"]["result"]["signRawPayloadResult"]
        return bytes.fromhex(r["r"]) + bytes.fromhex(r["s"])


# MARK: Withdrawal route


@dataclasses.dataclass(frozen=True)
class UnifoldTerms:
    min_received: Decimal
    slippage_pct: Decimal


def _transferable(margins: dict | None, cash: Decimal) -> Decimal:
    """Withdrawable USDC as the web app derives it from Nord margins."""
    if not margins:
        return Decimal(0)
    omf, imf, cmf, pn = (Decimal(str(margins[x])) for x in ("omf", "imf", "cmf", "pn"))
    room = min(omf - cmf, cash - cmf / Decimal("0.999"), omf - imf, omf - pn / 10)
    room -= Decimal("0.0001")
    return max(room, Decimal(0)).quantize(Decimal("0.000001"), rounding=ROUND_FLOOR)


def _unifold_terms(destinations: dict, deposits: dict) -> UnifoldTerms:
    def chain(data: dict) -> dict | None:
        chains = [
            c
            for t in data.get("data", [])
            if t.get("symbol") == WITHDRAWAL_TOKEN.symbol
            for c in t.get("chains", [])
            if c.get("chain_type") == "ethereum"
            and str(c.get("chain_id")) == str(WITHDRAWAL_NETWORK.chain_id)
        ]
        return utils.first(chains)

    dst, dep = chain(destinations), chain(deposits)
    for item in (dst, dep):
        if (
            item is None
            or item.get("token_address", "").lower() != WITHDRAWAL_TOKEN.address.lower()
            or int(item.get("decimals", -1)) != WITHDRAWAL_TOKEN.decimals
        ):
            raise ApiError("Unifold lists no N1 route to Arbitrum USDC")

    assert dep is not None
    minimum = Decimal(str(dep.get("minimum_deposit_amount_usd") or 0))
    slippage = Decimal(str(dep.get("max_slippage_percent") or 0))
    return UnifoldTerms(max(WITHDRAWAL_MIN_RECEIVED, minimum), slippage)


def _unifold_destination(recipient: str) -> dict:
    return {
        "destination_chain_type": "ethereum",
        "destination_chain_id": str(WITHDRAWAL_NETWORK.chain_id),
        "destination_token_address": WITHDRAWAL_TOKEN.address.lower(),
        "recipient_address": recipient,
    }


def _intent_wallet(rep: dict, recipient: str) -> dict:
    """The N1 intent wallet from Unifold deposit_addresses, checked against the request."""
    items = rep.get("data", [])
    wallet = utils.first([x for x in items if x.get("address_type") == "n1"])
    wallet = wallet or utils.first(items)
    want = {k: v.lower() for k, v in _unifold_destination(recipient).items()}
    if (
        wallet is None
        or not wallet.get("id")
        or not wallet.get("address")
        or wallet.get("action_type") != "withdraw"
        or any(str(wallet.get(k, "")).lower() != v for k, v in want.items())
    ):
        raise ApiError("Unifold returned an unexpected withdrawal wallet")
    return wallet


def _unifold_withdrawal(
    request_id: str, account_id: int, sender: str, wallet: dict, recipient: str, units: int
) -> dict:
    """Body of POST /v1/app/unifold-withdrawals."""
    return {
        "requestId": request_id,
        "sourceAccountId": account_id,
        "sourceWalletAddress": sender,
        "depositWalletId": wallet["id"],
        "withdrawalIntentAddress": wallet["address"],
        "finalRecipientAddress": recipient,
        "destinationChainType": "ethereum",
        "destinationChainId": str(WITHDRAWAL_NETWORK.chain_id),
        "destinationTokenAddress": WITHDRAWAL_TOKEN.address.lower(),
        "destinationTokenSymbol": WITHDRAWAL_TOKEN.symbol,
        "grossAmountBaseUnit": str(units),
    }


# MARK: Client


class N1Point(BaseModel):
    stage: str
    start_window: datetime
    points: Decimal


@bind_log_context
class N1Client:
    exchange = "n1"

    @classmethod
    def __type_check(cls) -> type[TradingClient]:
        return N1Client

    @classmethod
    def to_week_label(cls, dt: datetime) -> str:
        return utils.to_period_week(dt, genesis=_POINTS_GENESIS)

    @classmethod
    def from_config(cls, cfg: AccountConfig) -> Self:
        return cls(name=cfg.name, privkey=cfg.privkey.get_secret_value(), proxy=cfg.proxy)

    def __init__(self, name: str, privkey: str, proxy: str | None = None):
        self.name = name
        self.address = utils.parse_eth_key(privkey, name).address
        self._turnkey = N1Turnkey(privkey, proxy)
        self._session_key = Ed25519PrivateKey.generate()
        self._session_pubkey = self._session_key.public_key().public_bytes_raw()
        self._session_id: int | None = None
        self._account_id: int | None = None
        self.http = AsyncHttp(
            baseurl=NORD_API,
            headers={"Referer": f"{N1_APP}/", "Origin": N1_APP},
            proxy=proxy,
            cookies_file=f".cache/n1_{utils.short_addr(self.address)}_http.pkl",
        )
        self._n1 = AsyncHttp(
            baseurl=N1_API,
            headers={"Referer": f"{N1_APP}/", "Origin": N1_APP},
            proxy=proxy,
        )

    async def _call(self, method: HttpMethod, path: str, **kwargs):
        rep = await self.http.request(method, path, **kwargs)
        if rep.status_code == 404:
            raise NotFoundError("Not found", rep)
        if not rep.ok:
            raise ApiError("API error", rep)
        return rep.json()

    async def _n1_call(self, path: str, **kwargs) -> dict:
        rep = await self._n1.request("GET", path, **kwargs)
        if not rep.ok:
            raise ApiError("N1 app API error", rep)
        try:
            data = rep.json()
        except ValueError as e:
            raise ApiError("N1 app API returned invalid JSON", rep) from e
        if not isinstance(data, dict):
            raise ApiError(f"N1 app API returned {type(data).__name__}, expected object")
        return data

    # MARK: Auth

    async def _get_server_ts(self) -> int:
        return int(await self._call("GET", "/timestamp"))

    async def _nord_account(self) -> int | None:
        solana_addr = await self._turnkey.login()
        try:
            data = await self._call("GET", f"/user/{solana_addr}")
        except NotFoundError:
            return None
        return utils.first(data.get("accountIds") or [])

    async def _login(self) -> None:
        solana_addr = await self._turnkey.login()
        # logger.info(f"Turnkey Solana address: {solana_addr}")

        self._account_id = await self._nord_account()
        if self._account_id is None:
            addr = utils.short_addr(solana_addr)
            raise ApiError(
                f"Nord account not found for {addr} — connect wallet on app.n1.xyz first"
            )

        ts = await self._get_server_ts()
        user_pubkey = base58.b58decode(solana_addr)
        expiry = ts + 3600 * 24

        # CreateSession action (field 4)
        inner = _fb(1, user_pubkey) + _fb(2, self._session_pubkey) + _fv(3, expiry)
        action = _fv(1, ts) + _fb(4, inner)

        # user_sign: Turnkey signs hex(raw) with managed Ed25519 key
        raw = _vi(len(action)) + action
        sig = await self._turnkey.sign_payload(raw.hex())

        receipt = await self._submit_raw(action, sig)
        if "error" in receipt:
            raise ApiError(f"Nord CreateSession error code: {receipt['error']}")
        self._session_id = receipt.get("session_id")
        # logger.info(f"Nord session {self._session_id}, account {self._account_id}")

    async def _ensure_session(self) -> tuple[int, int]:
        await self.login()
        assert self._session_id is not None and self._account_id is not None
        return self._session_id, self._account_id

    async def _submit_raw(self, action: bytes, sig: bytes, *, retry: bool = True) -> dict:
        raw = _vi(len(action)) + action
        rep = await self.http.request(
            "POST",
            "/action",
            data=raw + sig,
            headers={"Content-Type": "application/octet-stream"},
            retry=retry,
        )
        if not rep.ok:
            raise ApiError("Nord /action failed", rep)
        return _read_receipt(rep.content)

    async def _action(self, kind_field: int, kind_data: bytes, nonce: int = 0) -> dict:
        ts = await self._get_server_ts()
        action = _fv(1, ts)
        if nonce:
            action += _fv(2, nonce)
        action += _fb(kind_field, kind_data)
        raw = _vi(len(action)) + action
        sig = self._session_key.sign(raw)
        receipt = await self._submit_raw(action, sig)
        if "error" in receipt:
            raise ApiError(f"Nord action error code: {receipt['error']}")
        return receipt

    @locked
    async def login(self, *, force: bool = False) -> None:
        if force:
            self.http.clear_cookies()
            self._n1.clear_cookies()
            self._session_key = Ed25519PrivateKey.generate()
            self._session_pubkey = self._session_key.public_key().public_bytes_raw()
            self._session_id = None
            self._account_id = None

        if self._session_id is None or self._account_id is None:
            await self._login()

    async def registered(self) -> bool:
        try:
            await self._ensure_session()
            return True
        except Exception:
            return False

    # MARK: Market info

    @ttl_cache(3600)
    async def _meta(self) -> dict:
        return await self._call("GET", "/info")

    async def _market(self, symbol: str) -> dict:
        info = await self._meta()
        sym = symbol.upper() + "USD"
        for m in info.get("markets", []):
            if m["symbol"] == sym:
                return m
        raise ApiError(f"Market not found: {symbol}")

    @ttl_cache(3600)
    async def get_symbols(self) -> list[str]:
        info = await self._meta()
        return [m["symbol"].removesuffix("USD") for m in info.get("markets", [])]

    async def is_symbol_tradeable(self, symbol: str, at: datetime, reduce_only=False) -> bool:
        return True

    async def get_lot_size(self, symbol: str) -> Decimal:
        m = await self._market(symbol)
        return Decimal(10) ** -m["sizeDecimals"]

    async def get_tick_size(self, symbol: str) -> Decimal:
        m = await self._market(symbol)
        return Decimal(10) ** -m["priceDecimals"]

    async def get_min_trade_usd(self, symbol: str) -> Decimal:
        return Decimal(10)

    # MARK: Prices

    @ttl_cache(5)
    async def get_bbo(self, symbol: str) -> tuple[Decimal, Decimal]:
        m = await self._market(symbol)
        ob = await self._call("GET", f"/market/{m['marketId']}/orderbook")
        bid = Decimal(str(ob["bids"][0][0])) if ob.get("bids") else Decimal(0)
        ask = Decimal(str(ob["asks"][0][0])) if ob.get("asks") else Decimal(0)
        return bid, ask

    @ttl_cache(5)
    async def get_order_book(self, symbol: str) -> OrderBook:
        m = await self._market(symbol)
        ob = await self._call("GET", f"/market/{m['marketId']}/orderbook")
        return OrderBook.build(bids=ob.get("bids", [])[:5], asks=ob.get("asks", [])[:5])

    async def get_price(self, symbol: str) -> Decimal:
        bid, ask = await self.get_bbo(symbol)
        return (bid + ask) / 2

    # MARK: History

    async def paged(self, path: str, since: datetime | None = None) -> list[dict]:
        page_size = 255
        records: list[dict] = []
        cursor: str | int | None = None
        seen_cursors: set[str | int] = set()

        while True:
            params: dict[str, str | int] = {"pageSize": str(page_size)}
            if path.startswith("/trades?"):
                params["paginationMode"] = "actionId"
            if since and cursor is None:
                params["since"] = since.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            if cursor is not None:
                params["startInclusive"] = cursor

            rep = await self.http.request("GET", path, params=params)
            if not rep.ok:
                logger.warning(f"Paged req failed: {path} {params} {rep.status_code} {rep.text}")
                break

            data = rep.json()
            batch = data.get("items", [])
            records.extend(batch)
            next_cursor = data.get("nextStartInclusive")
            if next_cursor is None:
                break
            if next_cursor in seen_cursors:
                raise ApiError(f"Pagination cursor did not advance for {path}")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        fields = ["actionId", "subActionId", "marketId", "tradeId", "orderId", "time"]
        for r in records:
            values = [str(r[x]) for x in fields if x in r]
            assert len(values) > 0, f"No ID fields found in record: {r}"
            r["uid"] = utils.sha256("-".join(values))

        rs = {r["uid"]: r for r in records}.values()  # dedupe by uid
        rs = sorted(rs, key=lambda r: r.get("time", 0))  # sort by time
        return rs

    # MARK: Account

    async def balance(self) -> Decimal:
        _, acc_id = await self._ensure_session()
        data = await self._call("GET", f"/account/{acc_id}")
        for bal in data.get("balances", []):
            if bal["token"] == "USDC":
                return Decimal(str(bal["amount"]))
        return Decimal(0)

    @ttl_cache(3600)
    async def get_fee_rates(self) -> tuple[Decimal, Decimal]:
        _, acc_id = await self._ensure_session()
        try:
            tier, brackets = await asyncio.gather(
                self._call("GET", f"/account/{acc_id}/fee/tier"),
                self._call("GET", "/fee/brackets/info"),
            )
            fees = dict(brackets)[tier]
            scale = Decimal(1_000_000)
            return (
                Decimal(str(fees["taker_fee_ppm"])) / scale,
                Decimal(str(fees["maker_fee_ppm"])) / scale,
            )
        except Exception:
            return Decimal("0.00035"), Decimal("0.0001")

    async def get_leverage(self, symbol: str) -> int | None:
        return None  # Nord uses risk-based margin; leverage in N1 is frontend-only

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        pass

    # MARK: Positions

    async def positions(self) -> list[Position]:
        _, acc_id = await self._ensure_session()
        data = await self._call("GET", f"/account/{acc_id}")

        info = await self._meta()
        market_map = {m["marketId"]: m for m in info.get("markets", [])}

        result = []
        for pos in data.get("positions", []):
            perp = pos.get("perp")
            if not perp:
                continue
            base_size = Decimal(str(perp["baseSize"]))
            if base_size == 0:
                continue
            m = market_map.get(pos["marketId"], {})
            symbol = m.get("symbol", str(pos["marketId"])).removesuffix("USD")
            side: Side = "bid" if perp.get("isLong", base_size > 0) else "ask"
            result.append(
                Position(
                    id=str(pos["marketId"]),
                    symbol=symbol,
                    side=side,
                    size=abs(base_size),
                    entry_price=Decimal(str(perp.get("price", 0))),
                    unrealized_pnl=Decimal(str(perp.get("sizePricePnl", 0))),
                )
            )
        return result

    async def close_position(self, position: Position) -> bool:
        close_side: Side = "ask" if position.side == "bid" else "bid"
        await self.market_order(position.symbol, close_side, position.size, reduce_only=True)
        return True

    async def close_all_positions(self) -> int:
        positions = await self.positions()
        for p in positions:
            await self.close_position(p)
        return len(positions)

    # MARK: Orders

    async def _place_order(
        self,
        symbol: str,
        side: Side,
        qty: Decimal,
        price: Decimal,
        fill_mode: int,
        reduce_only=False,
    ) -> Order:
        sess_id, acc_id = await self._ensure_session()
        m = await self._market(symbol)
        market_id = m["marketId"]
        price_dec, size_dec = m["priceDecimals"], m["sizeDecimals"]

        side_val = 1 if side == "bid" else 0
        price_int = int(price * Decimal(10) ** price_dec)
        size_int = int(qty * Decimal(10) ** size_dec)

        # PlaceOrder fields: session_id=1, market_id=2, side=3, fill_mode=4,
        # reduce_only=5, price=6, size=7, sender_account_id=34
        inner = (
            _fv(1, sess_id)
            + _fv(2, market_id)
            + _fv(3, side_val)
            + _fv(4, fill_mode)
            + _fv(5, int(reduce_only))
            + _fv(6, price_int)
            + _fv(7, size_int)
            + _fv(34, acc_id)
        )

        receipt = await self._action(7, inner)  # field 7 = place_order
        pr = receipt.get("place_result", {})
        fills = pr.get("fills", [])
        order_id = pr.get("order_id")

        if fills:
            total_qty = sum(
                (Decimal(str(f["size"])) * Decimal(10) ** -size_dec for f in fills), Decimal(0)
            )
            avg_px = sum(
                (Decimal(str(f["price"])) * Decimal(10) ** -price_dec for f in fills), Decimal(0)
            ) / len(fills)
            return Order(
                id=str(order_id or fills[0].get("order_id", 0)),
                symbol=symbol,
                side=side,
                size=qty,
                filled=total_qty,
                price=avg_px,
                status=OrderStatus.FILLED,
                reduce_only=reduce_only,
            )

        if order_id:
            return Order(
                id=str(order_id),
                symbol=symbol,
                side=side,
                size=qty,
                filled=Decimal(0),
                price=price,
                status=OrderStatus.OPEN,
                reduce_only=reduce_only,
            )

        raise ApiError(f"PlaceOrder: unexpected receipt: {receipt}")

    async def market_order(self, symbol: str, side: Side, qty: Decimal, reduce_only=False) -> Order:
        bid, ask = await self.get_bbo(symbol)
        mid = (bid + ask) / 2
        m = await self._market(symbol)
        tick = Decimal(10) ** -m["priceDecimals"]
        slippage = Decimal("1.05") if side == "bid" else Decimal("0.95")
        price = utils.round_to_tick_size(mid * slippage, tick)
        return await self._place_order(symbol, side, qty, price, 2, reduce_only)  # IOC

    async def limit_order(
        self, symbol: str, side: Side, qty: Decimal, price: Decimal, reduce_only=False
    ) -> Order:
        if reduce_only:
            # Nord rejects LIMIT and POST_ONLY with reduce_only=True (error 140 always).
            # Only IOC works for closing. If price moved and IOC finds no counterpart
            # (error 133), fall back to market which uses BBO ± slippage and always fills.
            try:
                return await self._place_order(symbol, side, qty, price, 2, reduce_only)  # IOC
            except ApiError as e:
                if "133" not in str(e):  # IMMEDIATE_ORDER_GOT_NO_FILLS
                    raise
                logger.warning(f"limit_order {symbol}: IOC got no fills, falling back to market")
                return await self.market_order(symbol, side, qty, reduce_only)

        return await self._place_order(symbol, side, qty, price, 0, reduce_only)  # LIMIT

    async def get_order(self, order_id: str) -> Order | None:
        try:
            o = await self._call("GET", f"/order/{order_id}")
        except NotFoundError:
            return None
        symbol = o.get("marketSymbol", "?").removesuffix("USD")
        raw_size = Decimal(str(o.get("placedSize") or 0))
        filled = Decimal(str(o.get("filledSize") or 0))
        price = Decimal(str(o.get("placedPrice") or 0))
        side: Side = "bid" if o.get("side") == "bid" else "ask"

        reason = o.get("finalizationReason")
        if reason == "Canceled":
            status = OrderStatus.CANCELED
        elif filled > 0 and filled >= raw_size:
            status = OrderStatus.FILLED
        else:
            status = OrderStatus.OPEN

        return Order(
            id=order_id,
            symbol=symbol,
            side=side,
            size=raw_size,
            filled=filled,
            price=price,
            status=status,
        )

    async def cancel_order(self, order: Order) -> bool:
        sess_id, acc_id = await self._ensure_session()
        # CancelOrderById: session_id=1, order_id=2, sender_account_id=33
        inner = _fv(1, sess_id) + _fv(2, int(order.id)) + _fv(33, acc_id)
        try:
            await self._action(8, inner)  # field 8 = cancel_order_by_id
            return True
        except ApiError as e:
            logger.warning(f"cancel_order failed: {e}")
            return False

    async def cancel_all_orders(self) -> int:
        _, acc_id = await self._ensure_session()
        data = await self._call("GET", f"/account/{acc_id}/orders", params={"pageSize": 100})
        items = data.get("items", data) if isinstance(data, dict) else data
        count = 0
        for o in items:
            oid = o.get("orderId")
            if not oid or o.get("finalizationReason"):
                continue
            dummy = Order(
                id=str(oid),
                symbol="?",
                side="bid",
                size=Decimal(0),
                filled=Decimal(0),
                price=None,
                status=OrderStatus.OPEN,
            )
            if await self.cancel_order(dummy):
                count += 1
        return count

    # MARK: Withdrawals

    async def _app(self, method: HttpMethod, path: str, body: dict | None = None) -> dict:
        """Authed api.n1.xyz call; the session proof signs this exact path and body."""
        await self._turnkey.login()
        data = "" if body is None else json.dumps(body, separators=(",", ":"))
        headers = self._turnkey.session_headers(method, path, data)
        if body is not None:
            headers["Content-Type"] = "application/json"
        rep = await self._n1.request(
            method, path, data=data or None, headers=headers, retry=method == "GET"
        )
        if not rep.ok or not rep.json().get("success"):
            raise ApiError(f"N1 {method} {path.split('?')[0]} failed", rep)
        return rep.json()["data"]

    async def _unifold(self, method: HttpMethod, path: str, body: dict | None = None) -> dict:
        rep = await self._n1.request(
            method,
            f"{UNIFOLD_API}{path}",
            json=body,
            headers={"x-publishable-key": UNIFOLD_KEY},
            retry=method == "GET",
        )
        if not rep.ok:
            raise ApiError(f"Unifold {path.split('?')[0]} failed", rep)
        return rep.json()

    @ttl_cache(3600)
    async def _unifold_terms(self) -> UnifoldTerms:
        destinations, deposits = await asyncio.gather(
            self._unifold(
                "GET",
                "/v1/public/tokens/supported_destination_tokens"
                "?action_type=withdraw&source_chain_type=n1",
            ),
            self._unifold("GET", "/v1/public/tokens/supported_deposit_tokens?action_type=withdraw"),
        )
        return _unifold_terms(destinations, deposits)

    async def _usdc(self) -> dict:
        token = utils.first([x for x in (await self._meta())["tokens"] if x["symbol"] == "USDC"])
        if token is None or token["decimals"] != WITHDRAWAL_TOKEN.decimals:
            raise ApiError("Unexpected Nord USDC token")
        return token

    async def withdrawal_info(self) -> WithdrawalInfo:
        terms = await self._unifold_terms()
        info = WithdrawalInfo(
            "N1",
            WITHDRAWAL_NETWORK,
            WITHDRAWAL_TOKEN,
            Decimal(0),
            Decimal(0),
            fee_included=True,
            note=f"Unifold delivers USDC with up to {terms.slippage_pct}% slippage",
        )
        acc_id = await self._nord_account()
        if acc_id is None:
            return dataclasses.replace(info, unavailable="not registered")

        account, availability = await asyncio.gather(
            self._call("GET", f"/account/{acc_id}"),
            self._app("GET", f"/v1/app/unifold-withdrawals/availability?sourceAccountId={acc_id}"),
        )
        balance = sum(
            (
                Decimal(str(x["amount"]))
                for x in account.get("balances", [])
                if x["token"] == "USDC"
            ),
            Decimal(0),
        )
        positions = [
            x for x in account.get("positions", []) if (x.get("perp") or {}).get("baseSize")
        ]
        orders = account.get("orders", [])
        blocker = None
        if positions and orders:
            blocker = "open positions and orders"
        elif positions:
            blocker = "open positions"
        elif orders:
            blocker = "open orders"
        fee = Decimal(availability.get("feeReserveBaseUnit") or 0).scaleb(
            -WITHDRAWAL_TOKEN.decimals
        )
        if not availability.get("available") or not availability.get("feeReserveBaseUnit"):
            blocker = f"Unifold {availability.get('unavailableReason') or 'unavailable'}"

        return dataclasses.replace(
            info,
            balance=balance,
            available=_transferable(account.get("margins"), balance),
            unavailable=blocker,
            fee=fee,
            min_amount=max(WITHDRAWAL_MIN, terms.min_received + fee),
        )

    async def _wait_for_unifold(self, withdrawal_id: str) -> str | None:
        deadline = time.monotonic() + WITHDRAWAL_TIMEOUT_SEC
        while time.monotonic() < deadline:
            try:
                data = await self._app("GET", "/v1/app/unifold-withdrawals")
            except REQUEST_ERRORS as e:
                logger.warning(f"N1 withdrawal {withdrawal_id} status unavailable: {e}")
                data = {"withdrawals": []}
            item = utils.first([x for x in data["withdrawals"] if x["id"] == withdrawal_id])
            status = item["status"] if item else "unknown"
            if item and status == "completed":
                return item["destinationTransactionHash"]
            if status in WITHDRAWAL_FAILED:
                raise ApiError(f"N1 withdrawal {withdrawal_id} is {status}")

            await asyncio.sleep(WITHDRAWAL_POLL_DELAY)

        raise ApiError(f"N1 withdrawal {withdrawal_id} not delivered in time")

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
        if amount < info.min_amount:
            raise ApiError(f"Withdrawal must be at least {info.min_amount} {symbol}")

        solana_addr, acc_id, token = await asyncio.gather(
            self._turnkey.login(), self._nord_account(), self._usdc()
        )
        assert acc_id is not None and self._turnkey.user_id is not None
        units = to_token_units(amount, WITHDRAWAL_TOKEN)
        rep = await self._unifold(
            "POST",
            "/v1/public/deposit_addresses",
            {
                "external_user_id": self._turnkey.user_id,
                **_unifold_destination(self.address),
                "action_type": "withdraw",
                "source_chain_type": "n1",
                "client_metadata": {},
            },
        )
        wallet = _intent_wallet(rep, self.address)
        request = _unifold_withdrawal(
            str(uuid.uuid4()), acc_id, solana_addr, wallet, self.address, units
        )
        data = await self._app("POST", "/v1/app/unifold-withdrawals", request)
        withdrawal_id = data["withdrawal"]["id"]
        path = f"/v1/app/unifold-withdrawals/{withdrawal_id}"

        async def cancel() -> None:
            try:
                await self._app("POST", f"{path}/cancel", {})
            except REQUEST_ERRORS as e:
                logger.warning(f"Cancel N1 withdrawal {withdrawal_id} failed: {e}")

        try:
            if data["verifiedWithdrawalIntentAddress"] != wallet["address"]:
                raise ApiError(f"N1 changed the withdrawal route: {withdrawal_id}")
            if data["withdrawal"]["status"] != "prepared" or data["withdrawal"]["nordActionId"]:
                raise ApiError(f"N1 withdrawal {withdrawal_id} already started")
            action = _withdraw_action(
                await self._get_server_ts(),
                token["tokenId"],
                units,
                base58.b58decode(wallet["address"]),
                base58.b58decode(solana_addr),
                token["symbol"],
                token["decimals"],
            )
            sig = await self._turnkey.sign_payload((_vi(len(action)) + action).hex())
            await self._app("POST", f"{path}/start-submission", {})
        except Exception:
            await cancel()
            raise

        try:
            receipt = await self._submit_raw(action, sig, retry=False)
        except REQUEST_ERRORS as e:
            raise ApiError(f"Nord Withdraw for {withdrawal_id} in unknown state: {e}") from e
        if "error" in receipt:
            await cancel()
            raise ApiError(f"Nord Withdraw for {withdrawal_id} failed: {receipt}")
        if "withdraw" not in receipt:
            raise ApiError(f"Nord Withdraw for {withdrawal_id} in unknown state: {receipt}")

        action_id, result = receipt["action_id"], receipt["withdraw"]
        try:
            await self._app("POST", f"{path}/nord-action", {"nordActionId": str(action_id)})
        except REQUEST_ERRORS as e:
            logger.warning(f"Attach Nord action {action_id} to {withdrawal_id} failed: {e}")

        net = Decimal(result["amount"]).scaleb(-token["decimals"])
        fee = Decimal(result["fee"]).scaleb(-token["decimals"])
        logger.info(
            f"Withdrawal submitted: {withdrawal_id}, action {action_id}, fee {fee:,.2f} {symbol}, "
            f"{net:,.2f} {symbol} to Unifold; waiting for delivery"
        )
        tx_hash = await self._wait_for_unifold(withdrawal_id)
        delivered = WITHDRAWAL_NETWORK.tx_url(tx_hash) if tx_hash else withdrawal_id
        logger.success(f"Withdrawal delivered: {delivered}")
        return withdrawal_id

    # MARK: Profile

    async def _fetch_points(self, solana_addr: str) -> dict:
        return await self._n1_call("/v1/app/points", params={"address": solana_addr})

    async def _points(self, solana_addr: str) -> tuple[Decimal, int | None]:
        data = await self._fetch_points(solana_addr)
        records = data.get("data", [])
        points = sum(
            (Decimal(str(d.get("points", 0))) for d in records),
            Decimal(0),
        )
        current = next((d for d in records if d.get("isCurrent")), {})
        return points, current.get("rank")

    async def points_history(self) -> list[N1Point]:
        solana_addr = await self._turnkey.login()
        data = await self._fetch_points(solana_addr)
        result = []
        for d in data.get("data", []):
            stage = d["stage"]
            if stage == "referral_rewards":
                start = _POINTS_GENESIS - timedelta(weeks=1)
            elif stage.startswith("week_"):
                week = stage.removeprefix("week_")
                if not week.isdigit():
                    continue
                start = _POINTS_GENESIS + timedelta(weeks=int(week) - 1)
            else:
                continue
            result.append(
                N1Point(stage=stage, start_window=start, points=Decimal(str(d["points"])))
            )
        return result

    async def _total_volume(self, acc_id: int) -> Decimal:
        data = await self._n1_call(
            "/v1/app/analytics/accounts/lifetime-volume",
            params={"accountIds": str(acc_id)},
        )
        return Decimal(str(data["data"]["lifetimeVolumeUsd"]))

    async def position_history(self, acc_id: int, since: datetime | None = None) -> list[dict]:
        return await self.paged(f"/account/{acc_id}/history/position", since)

    async def _total_pnl(self, acc_id: int) -> Decimal:
        positions, maker, taker = await asyncio.gather(
            self.position_history(acc_id),
            self.paged(f"/trades?makerId={acc_id}"),
            self.paged(f"/trades?takerId={acc_id}"),
        )
        pnl = sum(
            (
                Decimal(str(x.get("tradingPnl", 0))) + Decimal(str(x.get("fundingPnlDelta", 0)))
                for x in positions
            ),
            Decimal(0),
        )
        fees = sum((Decimal(str(x["makerFee"])) for x in maker), Decimal(0))
        fees += sum((Decimal(str(x["takerFee"])) for x in taker), Decimal(0))
        return pnl - fees

    async def profile(self) -> ProfileInfo:
        _, acc_id = await self._ensure_session()
        solana_addr = await self._turnkey.login()
        account, vol, pnl, (pts, rank) = await asyncio.gather(
            self._call("GET", f"/account/{acc_id}"),
            self._total_volume(acc_id),
            self._total_pnl(acc_id),
            self._points(solana_addr),
        )
        bal = Decimal(0)
        for b in account.get("balances", []):
            if b["token"] == "USDC":
                bal = Decimal(str(b["amount"]))

        addr = utils.short_addr(self.address)
        return ProfileInfo(addr=addr, balance=bal, volume=vol, pnl=pnl, points=pts, rank=rank)
