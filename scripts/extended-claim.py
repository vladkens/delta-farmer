# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Read the fine print, then sign it
"""Register Extended (extended.exchange) wallets for the XTEN airdrop, then withdraw and swap XTEN.

Quickstart:
1. Install uv and run from the Delta Farmer repository root.
2. Check every EVM wallet in configs/*.toml; it logs in and only reads:
    uv run scripts/extended-claim.py check
3. Register the eligible wallets: review the Terms summary and confirm once.
    uv run scripts/extended-claim.py claim
4. Once Extended has credited the XTEN, withdraw it to each wallet's own address:
    uv run scripts/extended-claim.py withdraw                  # Arbitrum; --chain ETH or ARC
5. Once the withdrawal has arrived, swap each wallet's XTEN on that chain to USDC:
    uv run scripts/extended-claim.py swap                      # Arbitrum; --chain ETH

Selecting wallets:
    uv run scripts/extended-claim.py check main mx01           # account names
    uv run scripts/extended-claim.py claim -c configs/omni.toml
    uv run scripts/extended-claim.py claim 0xYOUR_ADDRESS      # asks for the key if no config has it

How it works:
- Follows the web app: wallet screening (KYT), an EIP-712 signature of the
  XTEN Community Distribution Terms, then the allocation form with the wallet's own address.
- Logs in as the web app does: the wallet signs the login, and the STARK key derived from
  the wallet signs it too. Only wallets that already have an Extended account log in, and
  only when the derived key equals the account's, so no account or key is ever created.
- The Terms are signed only when their text matches the SHA-256 in the message to sign.
  The full text is saved under .cache/extended/ before the confirmation.
- Wallets without an Extended account, without points or already registered are skipped.
  A rerun continues where the last one stopped.
- Extended credits XTEN to the wallet's Main sub-account. `withdraw` sends all of it, as the
  web app does, to the same wallet address on the chosen chain; a wallet with a withdrawal
  still in progress is skipped, so a rerun never sends a second one.
- `swap` sells a wallet's whole XTEN balance on the chain for USDC through Relay, the same
  route as `move`. Each wallet shows its own quote and asks before it swaps.

Risks:
- Accepting the Terms is a legal agreement; read the full text first. Deadline: 31 Dec 2026.
- The allocation form is a one-time submission and cannot be edited.
- A sent withdrawal or swap cannot be cancelled; a swap pays gas in the chain's ETH.
- Terms clause 2.3 forbids a VPN or proxy that circumvents their checks; every request
  goes through the account's configured proxy.
- API changes may break the script; it refuses to sign a message it does not recognise.
"""

import argparse
import asyncio
import getpass
import hashlib
import re
import secrets
import sys
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from functools import partial
from pathlib import Path
from typing import Any

from curl_cffi.requests import errors
from eth_account.messages import SignableMessage, encode_defunct, encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_utils import to_checksum_address
from filelock import FileLock, Timeout
from pydantic import ValidationError

from lib import evm, stark_crypto
from lib.errors import AppError
from lib.http import ApiError, AsyncHttp, HttpMethod
from lib.models import AccountConfig
from lib.table import AutoTable, Column
from lib.utils import confirm, parse_eth_key

API_HOST = "api.starknet.extended.exchange"
API_URL = f"https://{API_HOST}"
SIGNING_DOMAIN = "extended.exchange"
SESSION_COOKIES = ("x10_access_token", "x10_refresh_token")
KEY_FIELDS = [
    {"name": "accountIndex", "type": "int8"},
    {"name": "wallet", "type": "address"},
    {"name": "tosAccepted", "type": "bool"},
]
REGISTRATION_FIELDS = [
    *KEY_FIELDS,
    {"name": "time", "type": "string"},
    {"name": "action", "type": "string"},
    {"name": "host", "type": "string"},
]
TERMS_TYPE = "AirdropTermsAcceptance"
TERMS_FIELDS = [{"name": "statement", "type": "string"}, {"name": "sha256", "type": "string"}]
ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ROOT / "configs"
CACHE = ROOT / ".cache" / "extended"
CONCURRENCY = 3
SCREENING_POLL_SEC = 1  # the web app polls the result every second
SCREENING_TIMEOUT_SEC = 120  # nothing is signed before the result, so a rerun is safe
XTEN = "XTENSPOT"
WITHDRAW_CHAIN = "ARB"
PENDING = ["CREATED", "IN_PROGRESS"]  # the statuses the web app shows as in progress
# The web app signs a withdrawal valid for 15 days plus a 14-day settlement buffer.
SETTLEMENT_DAYS = 15
SETTLEMENT_BUFFER_SEC = 14 * 24 * 3600
SWAP_TARGET = "USDC"
SWAP_MIN_USD = Decimal(1)  # below it the swap costs more gas than it returns

# Statuses, in the order the web app moves a wallet through them.
NO_ACCOUNT = "no account"
NOT_ELIGIBLE = "no points"
TERMS_REQUIRED = "terms required"
ALLOCATION_REQUIRED = "allocation required"
RECIPIENT_PENDING = "recipient must sign"
REGISTERED = "registered"


def typed_message(primary: str, fields: list[dict], message: dict) -> SignableMessage:
    types = {"EIP712Domain": [{"name": "name", "type": "string"}], primary: fields}
    domain = {"name": SIGNING_DOMAIN}
    return encode_typed_data(
        full_message={"types": types, "primaryType": primary, "domain": domain, "message": message}
    )


def stark_private_key(account: LocalAccount) -> int:
    """The Main account's STARK key, derived from a wallet signature as the SDK does."""
    message = {"accountIndex": 0, "wallet": account.address, "tosAccepted": True}
    signed = account.sign_message(typed_message("AccountCreation", KEY_FIELDS, message))
    return stark_crypto.private_key_from_eth_signature(signed.signature.to_0x_hex())


def login_payload(account: LocalAccount, stark_key: int, now: datetime) -> dict:
    """The web app's `/auth/register` body for an existing Main account."""
    public = stark_crypto.public_key(stark_key)
    creation = {
        "host": SIGNING_DOMAIN,
        "accountIndex": 0,
        "wallet": account.address,
        "tosAccepted": True,
        "action": "REGISTER",
        "time": now.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    l1 = account.sign_message(typed_message("AccountRegistration", REGISTRATION_FIELDS, creation))
    r, s = stark_crypto.sign(
        stark_crypto.pedersen_hash(int(account.address, 16), public), stark_key
    )
    return {
        "l1Signature": l1.signature.to_0x_hex(),
        "l2Key": hex(public),
        "l2Signature": {"r": hex(r), "s": hex(s)},
        "accountCreation": creation,
        "walletType": "EVM",
    }


@dataclass(frozen=True)
class WithdrawMeta:
    domain: stark_crypto.StarknetDomain
    collateral_id: str  # the asset's settlement id, sent as the API gives it
    precision: int
    resolution: int  # settlement units per token
    chains: list[str]


def read_withdraw_meta(starknet: dict, assets: list[dict], cctp: dict) -> WithdrawMeta:
    domain = stark_crypto.StarknetDomain(
        str(starknet["name"]),
        str(starknet["version"]),
        str(starknet["chainId"]),
        int(starknet["revision"]),
    )
    asset = next((x for x in assets if x.get("name") == XTEN), None)
    route = next((x for x in cctp.get("assets", []) if x.get("symbol") == XTEN), None)
    if asset is None or route is None:
        raise ValueError(f"Extended lists no {XTEN} asset or withdrawal route")
    return WithdrawMeta(
        domain=domain,
        collateral_id=str(asset["starkexId"]),
        precision=int(asset["precision"]),
        resolution=int(asset["starkexResolution"]),
        chains=[str(x) for x in route["withdrawalRoutes"]["chains"]],
    )


def withdrawal_expiration(now: datetime) -> int:
    ms = (now + timedelta(days=SETTLEMENT_DAYS) - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(
        milliseconds=1
    )
    return -(-ms // 1000) + SETTLEMENT_BUFFER_SEC


def withdrawal_payload(
    wallet: "Wallet",
    stark_key: int,
    meta: WithdrawMeta,
    amount: Decimal,
    chain: str,
    *,
    now: datetime,
    salt: int,
) -> dict:
    """The web app's `/user/withdrawal` body: the Main account sends XTEN through the bridge."""
    assert wallet.account_id is not None and wallet.vault is not None and wallet.bridge is not None
    units = amount * meta.resolution
    if amount <= 0 or units != units.to_integral_value():
        raise ValueError(f"Withdrawal amount {amount} does not fit the asset's resolution")

    # The bridge contract receives the XTEN and releases it to the wallet's address on `chain`.
    expiration = withdrawal_expiration(now)
    args = stark_crypto.withdrawal_hash(
        int(wallet.bridge, 16),
        wallet.vault,
        int(meta.collateral_id, 16),
        int(units),
        expiration,
        salt,
    )
    public = stark_crypto.public_key(stark_key)
    r, s = stark_crypto.sign(stark_crypto.message_hash(meta.domain, public, args), stark_key)
    return {
        "accountId": str(wallet.account_id),
        "amount": f"{amount.normalize():f}",
        "chainId": chain,
        "asset": XTEN,
        "settlement": {
            "recipient": wallet.bridge,
            "positionId": wallet.vault,
            "collateralId": meta.collateral_id,
            "amount": str(int(units)),
            "expiration": {"seconds": expiration},
            "salt": salt,
            "signature": {"r": f"{r:x}", "s": f"{s:x}"},
        },
    }


class Extended(AsyncHttp):
    def __init__(self, account: LocalAccount, proxy: str | None):
        super().__init__(baseurl=API_URL, headers={"Accept": "application/json"}, proxy=proxy)
        self.account = account
        self.logged_in = False
        self.stark_key: int | None = None
        self.account_id: int | None = None  # the sub-account the session acts on

    def _l1_headers(self, path: str) -> dict[str, str]:
        # The SDK's request signature; enough for `/user/accounts`, not for the airdrop.
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        signed = self.account.sign_message(encode_defunct(f"{path}@{now}".encode()))
        return {"L1_SIGNATURE": signed.signature.hex(), "L1_MESSAGE_TIME": now}

    async def api(
        self,
        method: HttpMethod,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
        signed: bool = True,
    ) -> Any:
        headers = self._l1_headers(path) if signed and not self.logged_in else {}
        if self.account_id is not None:
            headers["X-X10-ACTIVE-ACCOUNT"] = str(self.account_id)
        # A POST is sent once: a lost response must not submit the form a second time.
        retry = method == "GET"
        rep = await self.request(
            method, path, headers=headers, params=params, json=json, retry=retry
        )
        if rep.status_code == 204:
            return None
        try:
            obj = rep.json() if rep.ok else None
        except ValueError:
            obj = None
        if not isinstance(obj, dict) or obj.get("status") != "OK":
            raise ApiError(f"{method} {path}", rep)
        return obj.get("data")

    async def login(self, l2_key: str) -> None:
        """Log in to an existing Main account whose STARK key is `l2_key`."""
        stark_key = stark_private_key(self.account)
        if stark_crypto.public_key(stark_key) != int(l2_key, 16):
            raise ValueError("the STARK key derived from the wallet differs from the account's")

        body = login_payload(self.account, stark_key, datetime.now(UTC))
        path = "/auth/register"
        rep = await self.request("POST", path, params={"rememberMe": "true"}, json=body)
        if not rep.ok:
            raise ApiError(f"POST {path}", rep)

        # The session cookies name the web host; the API host takes them as well.
        tokens = {}
        for header in rep.headers.get_list("set-cookie"):
            name, _, rest = (header or "").partition("=")
            value = rest.split(";", 1)[0]
            if name in SESSION_COOKIES and value:
                tokens.setdefault(name, value)
        if set(tokens) != set(SESSION_COOKIES):
            raise ApiError(f"POST {path}: no session cookies", rep)

        for name, value in tokens.items():
            self.session.cookies.set(name, value, domain=API_HOST)
        self.logged_in = True
        self.stark_key = stark_key


@dataclass
class Wallet:
    name: str
    account: LocalAccount
    proxy: str | None
    exists: bool = False
    l2_key: str | None = None
    points: Decimal = Decimal(0)
    terms_signed: bool = False
    has_airdrop: bool = False
    recipient: str | None = None
    recipient_signed: bool = False
    account_id: int | None = None  # the Main sub-account, where the XTEN arrives
    vault: int | None = None
    bridge: str | None = None
    xten: Decimal = Decimal(0)  # available to withdraw
    withdrawals: int = 0  # withdrawals of the Main account still in progress
    error: str | None = None

    @property
    def address(self) -> str:
        return self.account.address

    @property
    def delegated(self) -> bool:
        # A wallet without points that another wallet chose as its allocation recipient.
        return self.points <= 0 and self.has_airdrop

    @property
    def status(self) -> str:
        if not self.exists:
            return NO_ACCOUNT
        if self.points <= 0 and not self.delegated:
            return NOT_ELIGIBLE
        if not self.terms_signed:
            return TERMS_REQUIRED
        if self.recipient is None and not self.delegated:
            return ALLOCATION_REQUIRED
        if not self.recipient_signed:
            return RECIPIENT_PENDING
        return REGISTERED


def apply_airdrop(wallet: Wallet, data: dict) -> None:
    wallet.has_airdrop = bool(data.get("hasAirdrop"))
    wallet.recipient_signed = bool(data.get("signed"))
    recipient = (data.get("wallet") or {}).get("address")
    wallet.recipient = to_checksum_address(recipient) if recipient else None


async def read_state(wallet: Wallet) -> None:
    async with Extended(wallet.account, wallet.proxy) as api:
        try:
            accounts = await api.api("GET", "/api/v1/user/accounts") or []
        except ApiError as e:
            # Unknown wallets get 401 or 404 here; a GET creates nothing.
            if e.rep is not None and e.rep.status_code in (401, 404):
                return
            raise

        if not accounts:
            return

        main = min(accounts, key=lambda x: int(x.get("accountIndex", 0)))
        wallet.exists = True
        wallet.l2_key = str(main["l2Key"])
        wallet.account_id = int(main["accountId"])
        wallet.vault = int(main["l2Vault"])
        wallet.bridge = str(main["bridgeStarknetAddress"])
        await api.login(wallet.l2_key)
        stats = await api.api("GET", "/api/v1/user/rewards/leaderboard/stats") or {}
        wallet.points = Decimal(str(stats.get("totalPoints") or 0))
        terms = await api.api("GET", "/api/v1/compliance/terms/status") or {}
        wallet.terms_signed = bool(
            ((terms.get("types") or {}).get(TERMS_TYPE) or {}).get("termsSigned")
        )
        apply_airdrop(wallet, await api.api("GET", "/api/v1/user/airdrop") or {})
        await read_funds(api, wallet)


async def read_funds(api: Extended, wallet: Wallet) -> None:
    """The Main account's XTEN and its withdrawals in progress."""
    api.account_id = wallet.account_id
    params = {"accountId": wallet.account_id}
    try:
        balances = await api.api("GET", "/api/v1/user/spot/balances", params=params) or []
    except ApiError as e:
        # An account that never held a spot asset gets 404 here.
        if e.rep is None or e.rep.status_code != 404:
            raise
        balances = []
    xten = next((x for x in balances if x.get("asset") == XTEN), {})
    wallet.xten = Decimal(str(xten.get("availableToWithdraw") or 0))
    params = {"type": "WITHDRAWAL", "status": PENDING, "accountId": wallet.account_id}
    wallet.withdrawals = len(
        await api.api("GET", "/api/v1/user/asset-operations", params=params) or []
    )


async def read_states(wallets: list[Wallet]) -> None:
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(wallet: Wallet) -> None:
        async with sem:
            wallet.error = None
            try:
                await read_state(wallet)
            except (ApiError, ValueError, KeyError, errors.RequestsError) as e:
                wallet.error = str(e)

    await asyncio.gather(*(one(x) for x in wallets))


def verify_terms(data: dict) -> str:
    """Return the SHA-256 of the Terms when the message to sign is the expected acceptance."""
    statement = data.get("statement") or ""
    typed = data.get("typedData") or {}
    message = typed.get("message") or {}
    if (
        typed.get("primaryType") != TERMS_TYPE
        or typed.get("domain") != {"name": SIGNING_DOMAIN}
        or (typed.get("types") or {}).get(TERMS_TYPE) != TERMS_FIELDS
        or set(message) != {"statement", "sha256"}
        or "XTEN Community Distribution Terms" not in str(message["statement"])
    ):
        raise ValueError("Unexpected Terms signature request; nothing signed")

    digest = hashlib.sha256(statement.encode()).hexdigest()
    if digest != message["sha256"]:
        raise ValueError("The Terms text does not match the hash to sign; nothing signed")
    return digest


def sign_terms(account: LocalAccount, typed: dict) -> str:
    signed = account.sign_message(encode_typed_data(full_message=typed))
    return signed.signature.to_0x_hex()


def terms_section(statement: str, title: str) -> list[str]:
    match = re.search(rf"^## \*\*{re.escape(title)}\*\*\n(.*?)(?=^## |\Z)", statement, re.S | re.M)
    if match is None:
        return []
    lines = match.group(1).splitlines()
    return [x[2:].replace("**", "").strip() for x in lines if x.startswith("- ")]


def show_terms(statement: str, digest: str) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"xten-terms-{digest[:12]}.md"
    path.write_text(statement, encoding="utf-8")
    print("\nXTEN Community Distribution Terms, summary:")
    for line in terms_section(statement, "TL;DR"):
        print(f"- {line}")
    excluded = terms_section(statement, "Schedule: Excluded Jurisdictions")
    if excluded:
        print(f"Excluded jurisdictions: {'; '.join(excluded)}.")
    print(f"Full text (SHA-256 {digest}): {path.relative_to(ROOT)}\n")


async def screen_wallet(api: Extended, address: str) -> None:
    job = await api.api("POST", "/api/v1/user/wallet/validation", json={"address": address})
    path = f"/api/v1/user/wallet/validation/{job['id']}"
    try:
        async with asyncio.timeout(SCREENING_TIMEOUT_SEC):
            while (result := await api.api("GET", path)) is None:  # 204 while it runs
                await asyncio.sleep(SCREENING_POLL_SEC)
    except TimeoutError:
        raise ValueError(
            f"wallet screening still running after {SCREENING_TIMEOUT_SEC}s; rerun"
        ) from None

    if result.get("result") != "SUCCESS":
        reason = result.get("rejectReason") or result.get("result")
        raise ValueError(f"wallet screening rejected the wallet: {reason}")


async def register(wallet: Wallet, digest: str | None) -> None:
    async with Extended(wallet.account, wallet.proxy) as api:
        assert wallet.l2_key is not None
        await api.login(wallet.l2_key)
        if not wallet.terms_signed:
            assert digest is not None
            await screen_wallet(api, wallet.address)
            print(f"  · {wallet.name}: wallet screening passed")
            terms = await api.api("GET", "/api/v1/compliance/terms", params={"type": TERMS_TYPE})
            if verify_terms(terms) != digest:
                raise ValueError("the Terms changed after the confirmation; rerun to review them")

            signature = sign_terms(wallet.account, terms["typedData"])
            body = {"type": TERMS_TYPE, "signature": signature}
            await api.api("POST", "/api/v1/compliance/terms", json=body)
            wallet.terms_signed = True
            print(f"  · {wallet.name}: Terms signed")
            apply_airdrop(wallet, await api.api("GET", "/api/v1/user/airdrop") or {})

        if wallet.status == ALLOCATION_REQUIRED:
            body = {"address": wallet.address}
            data = await api.api("POST", "/api/v1/user/airdrop/allocation", json=body)
            apply_airdrop(wallet, data or {})
            print(f"  · {wallet.name}: allocation submitted to its own address")


def print_table(wallets: list[Wallet]) -> None:
    found = [x for x in wallets if x.error is None]
    dsum = lambda xs: sum((x or Decimal(0) for x in xs), Decimal(0))  # noqa: E731
    table = AutoTable(
        Column("Wallet", justify="left"),
        Column("Address", justify="left"),
        Column("Points", fmt="{:,.2f}", total=dsum),
        Column("Terms", justify="left"),
        Column("Recipient", justify="left"),
        Column("Status", justify="left"),
        Column("XTEN", fmt="{:,.2f}", total=dsum),
        Column("Pending", justify="left"),
        title="Extended XTEN airdrop",
    )
    for w in found:
        if w.recipient is None:
            recipient = "-"
        elif w.recipient == w.address:
            recipient = "own"
        else:
            recipient = short(w.recipient)
        table.add_row(
            w.name,
            short(w.address),
            w.points,
            "signed" if w.terms_signed else "-",
            recipient,
            w.status,
            w.xten,
            str(w.withdrawals) if w.withdrawals else "-",
        )
    table.print()
    for w in wallets:
        if w.error is not None:
            print(f"  · {w.name} {short(w.address)}: {w.error}")


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def needs_action(wallet: Wallet) -> bool:
    return wallet.error is None and wallet.status in (TERMS_REQUIRED, ALLOCATION_REQUIRED)


def describe(wallet: Wallet) -> str:
    if wallet.status == ALLOCATION_REQUIRED:
        return "submit its own address as the allocation recipient"
    if wallet.delegated:
        return "wallet screening, sign the Terms (recipient chosen by another wallet)"
    return "wallet screening, sign the Terms, submit its own address as the recipient"


async def claim(wallets: list[Wallet]) -> int:
    todo = [x for x in wallets if needs_action(x)]
    if not todo:
        print("Nothing to register.")
        return 1 if any(x.error for x in wallets) else 0

    digest = None
    first = next((x for x in todo if not x.terms_signed), None)
    if first is not None:
        async with Extended(first.account, first.proxy) as api:
            assert first.l2_key is not None
            await api.login(first.l2_key)
            terms = await api.api("GET", "/api/v1/compliance/terms", params={"type": TERMS_TYPE})
        digest = verify_terms(terms)
        show_terms(terms["statement"], digest)

    print("Plan:")
    for w in todo:
        print(f"  · {w.name} {short(w.address)}: {describe(w)}")
    question = f"Register {len(todo)} wallet(s)?"
    if digest is not None:
        question = f"Accept the Terms above and register {len(todo)} wallet(s)?"
    if not confirm(question):
        print("Cancelled; nothing sent.")
        return 1

    failed = 0
    for w in todo:
        try:
            await register(w, digest)
        except (ApiError, ValueError, KeyError, errors.RequestsError) as e:
            failed += 1
            print(f"  · {w.name}: {e}")

    print()
    await read_states(wallets)
    print_table(wallets)
    return 1 if failed or any(x.error for x in wallets) else 0


def xten_text(amount: Decimal) -> str:
    return f"{amount.normalize():f} XTEN"


def withdraw_amount(wallet: Wallet, meta: WithdrawMeta) -> Decimal:
    return wallet.xten.quantize(Decimal(1).scaleb(-meta.precision), rounding=ROUND_DOWN)


async def send_withdrawal(wallet: Wallet, meta: WithdrawMeta, chain: str, amount: Decimal) -> None:
    async with Extended(wallet.account, wallet.proxy) as api:
        assert wallet.l2_key is not None
        await api.login(wallet.l2_key)
        assert api.stark_key is not None
        # The plan was confirmed on an earlier read: check it again right before signing.
        await read_funds(api, wallet)
        if wallet.withdrawals:
            raise ValueError("a withdrawal is already in progress; nothing sent")
        if withdraw_amount(wallet, meta) < amount:
            raise ValueError("the XTEN balance fell after the confirmation; nothing sent")

        salt = secrets.randbelow(2**31 - 1)  # the web app's salt range
        now = datetime.now(UTC)
        body = withdrawal_payload(wallet, api.stark_key, meta, amount, chain, now=now, salt=salt)
        try:
            op_id = await api.api("POST", "/api/v1/user/withdrawal", json=body)
        except errors.RequestsError as e:
            # A rerun sees a withdrawal that arrived as in progress and skips the wallet.
            raise ValueError(f"no response to the withdrawal, it may have arrived: {e}") from None
        print(f"  · {wallet.name}: withdrawal {op_id} of {xten_text(amount)} sent")


async def withdraw(wallets: list[Wallet], chain: str) -> int:
    funded = [x for x in wallets if x.error is None and x.xten > 0]
    if not funded:
        print("No XTEN to withdraw.")
        return 1 if any(x.error for x in wallets) else 0

    first = funded[0]
    async with Extended(first.account, first.proxy) as api:
        assert first.l2_key is not None
        await api.login(first.l2_key)
        meta = read_withdraw_meta(
            await api.api("GET", "/api/v1/info/starknet"),
            await api.api("GET", "/api/v1/info/assets"),
            await api.api("GET", "/api/v1/info/cctp"),
        )
    if chain not in meta.chains:
        raise ValueError(f"XTEN cannot be withdrawn to {chain}; routes: {', '.join(meta.chains)}")

    todo: list[tuple[Wallet, Decimal]] = []
    print(f"Plan, XTEN to each wallet's own address on {chain}:")
    for w in funded:
        amount = withdraw_amount(w, meta)
        if w.withdrawals:
            print(f"  · {w.name} {short(w.address)}: skipped, a withdrawal is in progress")
        elif amount > 0:
            todo.append((w, amount))
            print(f"  · {w.name} {short(w.address)}: {xten_text(amount)}")
    if not todo:
        print("Nothing to withdraw.")
        return 1 if any(x.error for x in wallets) else 0

    total = sum((x[1] for x in todo), Decimal(0))
    if not confirm(f"Withdraw {xten_text(total)} from {len(todo)} wallet(s) to {chain}?"):
        print("Cancelled; nothing sent.")
        return 1

    failed = 0
    for w, amount in todo:
        try:
            await send_withdrawal(w, meta, chain, amount)
        except (ApiError, ValueError, KeyError, errors.RequestsError) as e:
            failed += 1
            print(f"  · {w.name}: {e}")

    print()
    await read_states(wallets)
    print_table(wallets)
    return 1 if failed or any(x.error for x in wallets) else 0


def xten_token(cctp: dict, chain: str) -> evm.EvmToken:
    """XTEN's ERC-20 on `chain`, as Extended lists it for deposits there."""
    asset = next((x for x in cctp.get("assets", []) if x.get("symbol") == XTEN), {})
    routes = asset.get("depositRoutes") or []
    route = next((x for x in routes if x.get("chain") == chain), None)
    if route is None:
        raise ValueError(f"Extended lists no XTEN token on {chain}")
    return evm.EvmToken("XTEN", evm.to_addr(route["tokenAddress"]), int(asset["decimals"]))


async def swap_wallet(
    wallet: Wallet, network: evm.EvmNetwork, token: evm.EvmToken, target: evm.EvmToken
) -> None:
    async with evm.create_rpc(network, wallet.proxy) as rpc:
        await evm.check_chain(rpc, network.chain_id)
        balance = await evm.get_token_bal(rpc, token.address, wallet.address)
    if balance <= 0:
        print(f"  · {wallet.name}: no XTEN on {network.short_name}")
        return

    amount = Decimal(balance).scaleb(-token.decimals)
    print(f"\n{wallet.name} {short(wallet.address)}: {xten_text(amount)}")
    review = partial(evm.review_relay_swap, network, token, target)
    quote = await evm.relay_swap(
        wallet.account,
        network,
        token,
        target,
        "max",
        wallet.proxy,
        SWAP_MIN_USD,
        review_quote=review,
    )
    if quote is None:
        print(f"  · {wallet.name}: swap skipped")


async def swap(wallets: list[Wallet], chain: str) -> int:
    network = evm.EVM_NETWORKS.get(chain.lower())
    if network is None or SWAP_TARGET not in network.stables:
        raise ValueError(f"No swap to {SWAP_TARGET} on {chain}")

    first = wallets[0]
    async with Extended(first.account, first.proxy) as api:
        cctp = await api.api("GET", "/api/v1/info/cctp", signed=False)
    token = xten_token(cctp, chain)
    target = network.stables[SWAP_TARGET]

    failed = 0
    for w in wallets:
        try:
            await swap_wallet(w, network, token, target)
        except (ApiError, ValueError, TimeoutError, errors.RequestsError) as e:
            failed += 1
            print(f"  · {w.name}: {e}")
    return 1 if failed else 0


def load_rows(paths: list[Path]) -> list[dict]:
    rows = []
    for path in paths:
        with path.open("rb") as fp:
            try:
                rows.extend(tomllib.load(fp).get("accounts", []))
            except tomllib.TOMLDecodeError as e:
                raise ValueError(f"Invalid TOML in {path}: {e}") from None
    return rows


def to_wallet(row: dict, *, strict: bool) -> Wallet | None:
    try:
        config = AccountConfig.model_validate(row)
    except ValidationError as e:
        raise ValueError(f"Account '{row.get('name')}': {e.errors()[0]['msg']}") from None
    try:
        account = parse_eth_key(config.privkey.get_secret_value(), config.name)
    except AppError:
        if strict:
            raise
        return None  # another chain's key, such as a Solana one
    return Wallet(name=config.name, account=account, proxy=config.proxy)


def parse_targets(targets: list[str]) -> tuple[set[str], list[str]]:
    names, addresses = set(), []
    for target in targets:
        if not target.lower().startswith("0x"):
            names.add(target)
        elif re.fullmatch(r"0x[0-9a-fA-F]{40}", target):
            addresses.append(to_checksum_address(target))
        else:
            raise ValueError(f"Invalid wallet address: {target}")
    return names, addresses


def select_wallets(config_paths: list[str] | None, targets: list[str]) -> list[Wallet]:
    """Every EVM wallet of the configs without targets, else the named and listed ones."""
    paths = [Path(x) for x in config_paths] if config_paths else sorted(CONFIGS.glob("*.toml"))
    names, addresses = parse_targets(targets)
    found: dict[str, Wallet] = {}
    by_name: dict[str, set[str]] = {}
    for row in load_rows(paths):
        named = row.get("name") in names
        if targets and not named and not addresses:
            continue  # only names were asked for: other keys stay encrypted

        wallet = to_wallet(row, strict=named)
        if wallet is None or (targets and not named and wallet.address not in addresses):
            continue

        found.setdefault(wallet.address, wallet)
        if named:
            by_name.setdefault(wallet.name, set()).add(wallet.address)

    for name in sorted(names):
        if name not in by_name:
            raise ValueError(f"No account named '{name}' in {', '.join(map(str, paths))}")
        if len(by_name[name]) > 1:
            raise ValueError(f"Account '{name}' has different keys in several configs; use -c")

    for address in addresses:
        if address in found:
            continue
        key = getpass.getpass(f"Private key for {address} (hidden, local input): ")
        account = parse_eth_key(key.strip())
        if account.address != address:
            raise ValueError(f"The private key does not match {address}")
        found[address] = Wallet(name=short(address), account=account, proxy=None)

    return list(found.values())


async def run(args: argparse.Namespace) -> int:
    wallets = select_wallets(args.config, args.targets)
    if not wallets:
        print("No EVM wallets found.")
        return 1

    CACHE.mkdir(parents=True, exist_ok=True)
    if args.command == "swap":
        print(f"Swapping XTEN to {SWAP_TARGET} on {args.chain}; every swap asks first.")
        with FileLock(CACHE / "claim.lock", timeout=0):
            return await swap(wallets, args.chain)

    print(f"Checking {len(wallets)} EVM wallet(s) on Extended…", file=sys.stderr)
    await read_states(wallets)
    print_table(wallets)
    if args.command == "check":
        todo = sum(needs_action(x) for x in wallets)
        if todo:
            print(f"{todo} wallet(s) can be registered: run the 'claim' command.")
        return 1 if any(x.error for x in wallets) else 0

    with FileLock(CACHE / "claim.lock", timeout=0):
        if args.command == "withdraw":
            return await withdraw(wallets, args.chain)
        return await claim(wallets)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="extended-claim",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command")
    check_parser = commands.add_parser(
        "check",
        help="Show points, Terms and allocation status",
        description="Show each wallet's status. Only read requests are signed.",
    )
    claim_parser = commands.add_parser(
        "claim",
        help="Sign the Terms and submit the allocation",
        description="Register the eligible wallets after one confirmation.",
    )
    withdraw_parser = commands.add_parser(
        "withdraw",
        help="Withdraw all XTEN to each wallet's own address",
        description="Withdraw the Main account's XTEN after one confirmation.",
    )
    swap_parser = commands.add_parser(
        "swap",
        help=f"Swap each wallet's XTEN on a chain to {SWAP_TARGET}",
        description=f"Swap the XTEN each wallet holds on the chain to {SWAP_TARGET} via Relay, "
        "asking for every wallet.",
    )
    for command_parser in (withdraw_parser, swap_parser):
        command_parser.add_argument(
            "--chain",
            type=str.upper,
            default=WITHDRAW_CHAIN,
            help=f"Chain as Extended names it (default: {WITHDRAW_CHAIN})",
        )
    for command_parser in (check_parser, claim_parser, withdraw_parser, swap_parser):
        command_parser.add_argument(
            "-c",
            "--config",
            action="append",
            metavar="FILE",
            help="TOML config to read accounts from (repeatable; default: configs/*.toml)",
        )
        command_parser.add_argument(
            "targets",
            nargs="*",
            metavar="ACCOUNT_OR_ADDRESS",
            help="Account names or 0x addresses (default: every EVM wallet)",
        )
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return
    try:
        code = asyncio.run(run(args))
    except Timeout:
        parser.exit(1, "Another claim, withdraw or swap process is already running.\n")
    except (AppError, ApiError, ValueError, OSError, errors.RequestsError) as e:
        parser.exit(1, f"{e}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Interrupted. A rerun reads the state again and skips finished steps.\n")
    parser.exit(code)


if __name__ == "__main__":
    main()
