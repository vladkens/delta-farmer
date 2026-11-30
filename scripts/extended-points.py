#!/usr/bin/env python3
# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Points are forever, balances are not
"""Extended (extended.exchange) points and balances for configured EVM wallets — read-only.

Every request is a GET signed with the wallet's L1 key (`L1_SIGNATURE` over `{path}@{time}`,
the scheme of the official SDK's `get_accounts`). Nothing is onboarded and no API key is
created: a wallet without an Extended account is reported and skipped.

Spend is balance-derived: deposits − withdrawals (net of their fees) − what is still on the
account. Internal sub-account transfers are reported apart and never counted as spend. Only
operations in the collateral asset (USD) count: an XTEN airdrop withdrawal moves tokens, not
dollars.
`--fees` adds the trade fees and funding actually paid, as a cross-check of that number.

History (operations, trades, funding) and the points snapshot are cached per wallet and
sub-account in `.cache/extended_*.pkl`, synced incrementally: a later run only asks for rows
newer than the ones it has. Balance and open positions are always read live.

Usage:
  uv run scripts/extended-points.py                         # configs/accounts.toml
  uv run scripts/extended-points.py -c configs/accounts.toml -c configs/omni.toml
  uv run scripts/extended-points.py --epochs                # per-week points
  uv run scripts/extended-points.py --fees                  # trade fees and funding paid
  uv run scripts/extended-points.py --force                 # refresh cached history
  uv run scripts/extended-points.py --no-proxy              # ignore configured proxies
"""

import argparse
import asyncio
import os
import sys
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlencode

from eth_account import Account
from eth_account.messages import encode_defunct
from pydantic import BaseModel

from lib.http import AsyncHttp
from lib.models import AccountConfig
from lib.store import DataStore
from lib.table import AutoTable, Column
from lib.utils import short_addr

BASE_URL = "https://api.starknet.extended.exchange"
DEFAULT_CONFIG = "configs/accounts.toml"
CACHE = os.path.join(os.path.dirname(__file__), "..", ".cache")
CONCURRENCY = 3
SYNC_TTL = 3600
PAGE_SIZE = 200
MAX_PAGES = 100  # 20k rows per endpoint, enough for a farm account
HISTORY_START = datetime(2024, 1, 1, tzinfo=UTC)  # before Extended mainnet


class ExtendedOperation(BaseModel):
    """A deposit, withdrawal or sub-account transfer, as the exchange recorded it."""

    id: str
    kind: str
    asset: int  # an id from /api/v1/info/assets
    created_at: datetime
    amount: Decimal
    fee: Decimal


class ExtendedTrade(BaseModel):
    id: str
    created_at: datetime
    volume: Decimal
    fee: Decimal


class ExtendedFunding(BaseModel):
    id: str
    created_at: datetime
    fee: Decimal  # positive is paid by the account, negative is received


@dataclass
class SubAccount:
    id: int
    index: int
    name: str
    equity: Decimal = Decimal(0)
    positions: int = 0
    deposits: Decimal = Decimal(0)
    withdrawals: Decimal = Decimal(0)  # gross out, as debited
    withdraw_fees: Decimal = Decimal(0)
    transfers: Decimal = Decimal(0)  # signed, between own sub-accounts
    trade_fees: Decimal | None = None
    funding: Decimal | None = None
    synced_at: datetime | None = None

    @property
    def spend(self) -> Decimal:
        got_back = self.withdrawals - self.withdraw_fees
        return self.deposits - got_back - self.equity


@dataclass
class Wallet:
    name: str
    address: str
    error: str | None = None
    exists: bool = False
    subs: list[SubAccount] = field(default_factory=list)
    points: Decimal = Decimal(0)
    rank: int | None = None
    league: str = ""
    seasons: dict[int, Decimal] = field(default_factory=dict)
    epochs: list[tuple[int, int, str, str, Decimal]] = field(default_factory=list)
    synced_at: datetime | None = None

    @property
    def equity(self) -> Decimal:
        return sum((x.equity for x in self.subs), Decimal(0))

    @property
    def positions(self) -> int:
        return sum(x.positions for x in self.subs)

    @property
    def deposits(self) -> Decimal:
        return sum((x.deposits for x in self.subs), Decimal(0))

    @property
    def withdrawals(self) -> Decimal:
        return sum((x.withdrawals for x in self.subs), Decimal(0))

    @property
    def transfers(self) -> Decimal:
        return sum((x.transfers for x in self.subs), Decimal(0))

    @property
    def spend(self) -> Decimal:
        return sum((x.spend for x in self.subs), Decimal(0))

    @property
    def trade_fees(self) -> Decimal | None:
        vals = [x.trade_fees for x in self.subs if x.trade_fees is not None]
        return sum(vals, Decimal(0)) if vals else None

    @property
    def funding(self) -> Decimal | None:
        vals = [x.funding for x in self.subs if x.funding is not None]
        return sum(vals, Decimal(0)) if vals else None


class NoAccount(Exception):
    pass


class ExtendedClient:
    def __init__(self, privkey: str, proxy: str | None):
        self.account = Account.from_key(privkey)
        headers = {"accept": "application/json"}
        self.http = AsyncHttp(baseurl=BASE_URL, headers=headers, proxy=proxy)

    def _headers(self, signed_path: str, account_id: int | None) -> dict[str, str]:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        msg = encode_defunct(f"{signed_path}@{now}".encode())
        headers = {
            "L1_SIGNATURE": self.account.sign_message(msg).signature.hex(),
            "L1_MESSAGE_TIME": now,
        }
        if account_id is not None:
            headers["X-X10-ACTIVE-ACCOUNT"] = str(account_id)

        return headers

    async def _request(self, path: str, account_id: int | None, params: list | None) -> dict | None:
        query = urlencode(params) if params else ""
        attempts = [path]
        if query:
            # The SDK signs the bare path; a server that wants the query signed gets a retry.
            attempts.append(f"{path}?{query}")

        rep = None
        for signed_path in attempts:
            headers = self._headers(signed_path, account_id)
            rep = await self.http.request("GET", path, headers=headers, params=params)
            if rep.status_code == 404 and path.endswith("/user/balance"):
                return None  # documented: 404 when the balance is 0

            if rep.status_code != 401:
                break

        assert rep is not None
        body = rep.text.strip()
        if rep.status_code != 200:
            raise RuntimeError(f"GET {path}: {rep.status_code} {body[:300]}")

        obj = rep.json()
        if obj.get("status") != "OK":
            raise RuntimeError(f"GET {path}: {body[:300]}")

        return obj

    async def get(self, path: str, account_id: int | None = None, params: list | None = None):
        obj = await self._request(path, account_id, params)
        return obj.get("data") if obj else None

    async def get_paged(
        self,
        path: str,
        account_id: int,
        params: list | None = None,
        *,
        since: datetime | None = None,
        time_key: str = "time",
    ) -> list[dict]:
        """Follow the documented cursor pagination; every page is a plain GET.

        All three history endpoints return newest first, so a sync that already has history
        stops at the first row it has seen instead of walking the whole account again.
        """
        out: list[dict] = []
        cursor = None
        for _ in range(MAX_PAGES):
            page_params = list(params or []) + [("limit", str(PAGE_SIZE))]
            if cursor is not None:
                page_params.append(("cursor", str(cursor)))

            obj = await self._request(path, account_id, page_params) or {}
            rows = obj.get("data") or []
            for row in rows:
                if since is not None and _row_time(row, time_key) < since:
                    return out

                out.append(row)

            cursor = (obj.get("pagination") or {}).get("cursor")
            if not rows or cursor is None or len(rows) < PAGE_SIZE:
                break

        return out

    async def operations(self, account_id: int, since: datetime | None) -> list[ExtendedOperation]:
        params = [("status", "COMPLETED")]
        if since is not None:
            params.append(("startTime", str(_to_ms(since))))

        rows = await self.get_paged("/api/v1/user/assetOperations", account_id, params, since=since)
        return [
            ExtendedOperation(
                id=str(row["id"]),
                kind=str(row.get("type") or ""),
                asset=int(row["asset"]),
                created_at=_row_time(row, "time"),
                amount=Decimal(str(row.get("amount") or 0)),
                fee=Decimal(str(row.get("fee") or 0)),
            )
            for row in rows
        ]

    async def trades(self, account_id: int, since: datetime | None) -> list[ExtendedTrade]:
        rows = await self.get_paged(
            "/api/v1/user/trades", account_id, since=since, time_key="createdTime"
        )
        return [
            ExtendedTrade(
                id=str(row["id"]),
                created_at=_row_time(row, "createdTime"),
                volume=Decimal(str(row.get("value") or 0)),
                fee=Decimal(str(row.get("fee") or 0)) + Decimal(str(row.get("builderFee") or 0)),
            )
            for row in rows
        ]

    async def funding(self, account_id: int, since: datetime | None) -> list[ExtendedFunding]:
        # startTime is required by the API, so an un-synced store asks from before mainnet.
        # The server filters by it; the row order is undocumented here, so no early stop.
        start = since or HISTORY_START
        params = [("startTime", str(_to_ms(start)))]
        rows = await self.get_paged("/api/v1/user/funding/history", account_id, params)
        return [
            ExtendedFunding(
                id=str(row["id"]),
                created_at=_row_time(row, "paidTime"),
                fee=Decimal(str(row.get("fundingFee") or 0)),
            )
            for row in rows
        ]

    async def points(self, account_id: int) -> dict:
        stats = await self.get("/api/v1/user/rewards/leaderboard/stats", account_id) or {}
        earned = await self.get("/api/v1/user/rewards/earned", account_id) or []

        seasons: dict[int, Decimal] = {}
        epochs: list[tuple[int, int, str, str, Decimal]] = []
        for season in earned:
            sid = int(season.get("seasonId", 0))
            total = Decimal(0)
            for ep in season.get("epochRewards") or []:
                pts = Decimal(str(ep.get("pointsReward") or 0))
                total += pts
                if pts:
                    epochs.append((sid, int(ep["epochId"]), ep["startDate"], ep["endDate"], pts))

            seasons[sid] = total

        return {
            "id": "total",
            "points": Decimal(str(stats.get("totalPoints") or 0)),
            "rank": stats.get("rank"),
            "league": str(stats.get("tradingRewardLeague") or ""),
            "seasons": seasons,
            "epochs": epochs,
        }

    async def close(self) -> None:
        await self.http.close()


def _to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _row_time(row: dict, key: str) -> datetime:
    return datetime.fromtimestamp(int(row.get(key) or 0) / 1000, tz=UTC)


def _store_path(address: str, sub_id: int, kind: str) -> str:
    return os.path.join(CACHE, f"extended_{short_addr(address)}_{sub_id}_{kind}.pkl")


async def sync_operations(
    client: ExtendedClient, address: str, sub_id: int, ttl: int
) -> DataStore[ExtendedOperation]:
    # Not "ops": those caches predate the asset id, so their airdrop rows would pass as dollars.
    store = DataStore(_store_path(address, sub_id, "operations"), model=ExtendedOperation)
    return await store.sync(lambda since: client.operations(sub_id, since), ttl_sec=ttl)


async def sync_trades(
    client: ExtendedClient, address: str, sub_id: int, ttl: int
) -> DataStore[ExtendedTrade]:
    store = DataStore(_store_path(address, sub_id, "trades"), model=ExtendedTrade)
    return await store.sync(lambda since: client.trades(sub_id, since), ttl_sec=ttl)


async def sync_funding(
    client: ExtendedClient, address: str, sub_id: int, ttl: int
) -> DataStore[ExtendedFunding]:
    store = DataStore(_store_path(address, sub_id, "funding"), model=ExtendedFunding)
    return await store.sync(
        lambda since: client.funding(sub_id, since), ttl_sec=ttl, lookback_sec=3600
    )


async def sync_points(client: ExtendedClient, address: str, sub_id: int, ttl: int) -> dict:
    store = DataStore(_store_path(address, sub_id, "points"))
    if store.needs_sync(ttl):
        snapshot = await client.points(sub_id)
        if snapshot["points"] or snapshot["rank"] is not None:
            store.upsert([snapshot])
            store.update_sync_time()
            store.save()

    records = store.get_all()
    return records[0] if records else {}


async def collateral_assets(proxy: str | None) -> set[int]:
    """Ids of the collateral assets, the only ones whose operations move dollars."""
    http = AsyncHttp(baseurl=BASE_URL, headers={"accept": "application/json"}, proxy=proxy)
    try:
        rep = await http.request("GET", "/api/v1/info/assets")
    finally:
        await http.close()

    obj = rep.json() if rep.status_code == 200 else {}
    ids = {int(x["id"]) for x in obj.get("data") or [] if x.get("isCollateral")}
    if not ids:
        raise RuntimeError(f"GET /api/v1/info/assets: {rep.status_code} {rep.text.strip()[:300]}")

    return ids


def apply_operations(sub: SubAccount, ops: list[ExtendedOperation], collateral: set[int]) -> None:
    for op in ops:
        if op.asset not in collateral:
            continue

        if op.kind == "DEPOSIT":
            sub.deposits += op.amount
        elif op.kind == "WITHDRAWAL":
            sub.withdrawals += -op.amount  # debited, so negative in the API
            sub.withdraw_fees += op.fee
        elif op.kind == "TRANSFER":
            sub.transfers += op.amount


async def load_wallet(
    cfg: AccountConfig,
    proxy: str | None,
    collateral: set[int],
    *,
    with_fees: bool = False,
    force: bool = False,
) -> Wallet:
    client = ExtendedClient(cfg.privkey.get_secret_value(), proxy)
    wallet = Wallet(name=cfg.name, address=client.account.address)
    ttl = 0 if force else SYNC_TTL
    try:
        try:
            accounts = await client.get("/api/v1/user/accounts") or []
        except RuntimeError as e:
            # Unknown wallets get 401/404 here; nothing is created by a GET.
            if any(f": {code} " in str(e) for code in (401, 404)):
                raise NoAccount(str(e)) from None
            raise

        if not accounts:
            raise NoAccount("no sub-accounts")

        wallet.exists = True
        addr = wallet.address
        for acc in sorted(accounts, key=lambda x: x.get("accountIndex", 0)):
            sub = SubAccount(
                id=int(acc["accountId"]),
                index=int(acc.get("accountIndex", 0)),
                name=str(acc.get("description") or ""),
            )
            # Balance and positions are live state, the histories come from the store.
            balance = await client.get("/api/v1/user/balance", sub.id)
            sub.equity = Decimal(str((balance or {}).get("equity") or 0))
            positions = await client.get("/api/v1/user/positions", sub.id) or []
            sub.positions = len(positions)
            ops = await sync_operations(client, addr, sub.id, ttl)
            apply_operations(sub, ops.get_all(), collateral)
            sub.synced_at = ops.get_last_sync()
            if with_fees:
                trades = await sync_trades(client, addr, sub.id, ttl)
                sub.trade_fees = sum((x.fee for x in trades.get_all()), Decimal(0))
                payments = await sync_funding(client, addr, sub.id, ttl)
                sub.funding = sum((x.fee for x in payments.get_all()), Decimal(0))

            wallet.subs.append(sub)

        snapshot = await sync_points(client, addr, wallet.subs[0].id, ttl)
        wallet.points = snapshot.get("points") or Decimal(0)
        wallet.rank = snapshot.get("rank")
        wallet.league = snapshot.get("league") or ""
        wallet.seasons = snapshot.get("seasons") or {}
        wallet.epochs = snapshot.get("epochs") or []
        synced = [s.synced_at for s in wallet.subs if s.synced_at is not None]
        wallet.synced_at = max(synced) if synced else None
    except NoAccount as e:
        wallet.error = f"no Extended account ({e})"
    except Exception as e:
        wallet.error = str(e)
    finally:
        await client.close()

    return wallet


def load_evm_accounts(path: str) -> list[AccountConfig]:
    with open(path, "rb") as fp:
        obj = tomllib.load(fp)

    items = [x for x in obj.get("accounts", []) if x.get("type", "evm") == "evm"]
    return [AccountConfig.model_validate(x) for x in items]


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def print_report(wallets: list[Wallet], show_epochs: bool, show_fees: bool) -> None:
    found = [x for x in wallets if x.exists]
    seasons = sorted({sid for w in found for sid in w.seasons})
    dsum = lambda xs: sum((x or Decimal(0) for x in xs), Decimal(0))  # noqa: E731
    per_point = lambda row: row["Spend $"] / row["Points"]  # noqa: E731

    table = AutoTable(
        Column("Wallet", justify="left"),
        Column("Address", justify="left"),
        Column("Subs", total=sum),
        Column("Points", fmt="{:,.2f}", total=dsum),
        *[Column(f"S{sid}", fmt="{:,.2f}", total=dsum) for sid in seasons],
        Column("Rank"),
        Column("League", justify="left"),
        Column("Equity $", fmt="{:,.2f}", total=dsum),
        Column("Pos", total=sum),
        Column("Spend $", fmt="{:,.2f}", total=dsum),
        Column("$/Pt", fmt="{:,.4f}", compute=per_point),
        title="Extended",
    )
    for w in found:
        table.add_row(
            w.name,
            short(w.address),
            len(w.subs),
            w.points,
            *[w.seasons.get(sid, Decimal(0)) for sid in seasons],
            w.rank,
            w.league,
            w.equity,
            w.positions,
            w.spend,
        )

    table.print()

    cost_columns = []
    if show_fees:
        cost_columns.append(Column("Fees $", fmt="{:,.4f}", total=dsum))
        cost_columns.append(Column("Funding $", fmt="{:,.4f}", total=dsum))

    subs = AutoTable(
        Column("Wallet", justify="left"),
        Column("Sub", justify="left"),
        Column("Id"),
        Column("Equity $", fmt="{:,.2f}", total=dsum),
        Column("Pos", total=sum),
        Column("Dep $", fmt="{:,.2f}", total=dsum),
        Column("Wdr $", fmt="{:,.2f}", total=dsum),
        Column("Xfer $", fmt="{:,.2f}", total=dsum),
        Column("Spend $", fmt="{:,.2f}", total=dsum),
        *cost_columns,
    )
    for w in found:
        for s in w.subs:
            costs = [s.trade_fees, s.funding] if show_fees else []
            subs.add_row(
                w.name,
                f"{s.index} {s.name}".strip(),
                s.id,
                s.equity,
                s.positions,
                s.deposits,
                s.withdrawals,
                s.transfers,
                s.spend,
                *costs,
            )

    subs.print()

    if show_epochs:
        weeks: dict[tuple, dict[str, Decimal]] = defaultdict(dict)
        for w in found:
            for sid, eid, start, end, pts in w.epochs:
                weeks[(sid, eid, start[:10], end[:10])][w.name] = pts

        names = [w.name for w in found if w.epochs]
        ep = AutoTable(
            Column("Season"),
            Column("Epoch"),
            Column("Dates", justify="left"),
            *[Column(n, fmt="{:,.2f}", total=dsum) for n in names],
            Column("Total", fmt="{:,.2f}", total=dsum),
        )
        for (sid, eid, start, end), row in sorted(weeks.items()):
            vals = [row.get(n) for n in names]
            ep.add_row(sid, eid, f"{start} → {end}", *vals, dsum(vals))

        ep.print()

    for w in wallets:
        if not w.exists:
            print(f"  · {w.name} {short(w.address)}: {w.error}")

    synced = [w.synced_at for w in found if w.synced_at is not None]
    if synced:
        last = min(synced).strftime("%Y-%m-%d %H:%M")
        print(f"\033[2m  · cached data (synced {last} UTC) — run with --force to refresh\033[0m")


async def run(args: argparse.Namespace) -> int:
    paths = args.config or [DEFAULT_CONFIG]
    seen: dict[str, AccountConfig] = {}
    for path in paths:
        try:
            configs = load_evm_accounts(path)
        except Exception as e:
            print(f"Failed to load {path}: {e}", file=sys.stderr)
            return 1

        for cfg in configs:
            try:
                addr = Account.from_key(cfg.privkey.get_secret_value()).address
            except Exception:
                print(f"  · {path}: {cfg.name} is not an EVM key, skipped", file=sys.stderr)
                continue

            seen.setdefault(addr, cfg)

    print(f"Checking {len(seen)} EVM wallets from {', '.join(paths)}", file=sys.stderr)
    first = next(iter(seen.values()), None)
    try:
        collateral = await collateral_assets(None if args.no_proxy or not first else first.proxy)
    except Exception as e:
        print(f"Failed to read Extended assets: {e}", file=sys.stderr)
        return 1

    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(cfg: AccountConfig) -> Wallet:
        async with sem:
            proxy = None if args.no_proxy else cfg.proxy
            return await load_wallet(cfg, proxy, collateral, with_fees=args.fees, force=args.force)

    wallets = await asyncio.gather(*(one(cfg) for cfg in seen.values()))
    print_report(list(wallets), args.epochs, args.fees)
    return 0


def main():
    cli = argparse.ArgumentParser(prog="extended-points", description=__doc__.splitlines()[0])
    cli.add_argument(
        "-c",
        "--config",
        action="append",
        metavar="FILE",
        help=f"accounts TOML file (repeatable, default: {DEFAULT_CONFIG})",
    )
    cli.add_argument("--epochs", action="store_true", help="show points per epoch (week)")
    cli.add_argument("--fees", action="store_true", help="also read trade fees and funding paid")
    cli.add_argument("-f", "--force", action="store_true", help="refresh cached history now")
    cli.add_argument("--no-proxy", action="store_true", help="ignore configured proxies")
    args = cli.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
