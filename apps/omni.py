# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | No AI was harmed making this
import argparse
import asyncio
import os
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Self

from pydantic import Field, SecretStr, field_validator

from clients.omni import OmniClient, OmniCompetitionStatus, OmniPoint
from lib.cli import create_cli, run_app, select_account, setup_app
from lib.crypto import decrypt_value, is_encrypted
from lib.errors import AppError
from lib.http import ApiError
from lib.store import DataStore
from lib.table import AutoTable, Column, PeriodRow, render_stats
from lib.utils import ask, confirm, gather_accs, parse_filter, short_addr, to_period_day
from strategy import load_config
from strategy.deposit import DepositConfig, run_deposits
from strategy.runner import close_all, print_positions, run_strategy
from strategy.withdrawal import run_withdrawals


class OmniConfig(DepositConfig):
    captcha_key: SecretStr = Field(default=SecretStr(""), repr=False)

    @field_validator("captcha_key", mode="before")
    @classmethod
    def decrypt_captcha_key(cls, v: str) -> str:
        return decrypt_value(v) if is_encrypted(v) else v

    @classmethod
    def load(cls, filepath: str) -> Self:
        return load_config(cls, filepath)


# MARK: Storages


async def sync_raw(acc: OmniClient, endpoint: str, ttl: int) -> list[dict]:
    store_name = endpoint.strip("/").replace("/", "_")
    store_path = f".cache/omni_{short_addr(acc.address)}_{store_name}.pkl"
    store = DataStore(store_path, id_key="id")
    await store.sync(lambda since: acc.fetch_history(endpoint, since=since), ttl)
    return store.get_all()


async def sync_points(acc: OmniClient, ttl: int) -> list[OmniPoint]:
    store_path = f".cache/omni_{short_addr(acc.address)}_points.pkl"
    store = DataStore(store_path, id_key="start_window", model=OmniPoint)
    await store.sync(lambda _: acc.points(), ttl_sec=ttl)
    return store.get_all()


# MARK: Reports


async def print_info(accs: list[OmniClient]):
    tbl = AutoTable(
        Column("", justify="left"),
        Column("Account", justify="left"),
        Column("Address", justify="left"),
        Column("Volume", "{:,.0f}", total=sum),
        Column("Burn", "{:,.2f}", total=sum),
        Column("Points", "{:,.1f}", total=sum),
        Column("P/Price", "{:,.2f}", compute=lambda r: r["Burn"] / r["Points"]),
        Column("Balance", "{:,.2f}", total=sum),
        Column("Rank", justify="right"),
        Column("Boost", "{:.0%}"),
        Column("Ref", justify="left"),
    )

    async def row(acc: OmniClient):
        p = await acc.profile() if await acc.registered() else None
        a = short_addr(acc.address)
        if not p:
            return ("✗", acc.name, a, 0, 0, 0, 0, "", 0, "")
        return (
            "✓",
            acc.name,
            a,
            p.volume,
            -p.pnl,
            p.points,
            p.balance,
            p.rank,
            p.referral_boost,
            p.ref_code,
        )

    for r in await gather_accs(accs, row):
        tbl.add_row(*r)

    tbl.print()


async def print_stats(accs: list[OmniClient], period="week", filter_period="all", force=False):
    gcnt = defaultdict(lambda: defaultdict(int))
    gpnl = defaultdict(lambda: defaultdict(Decimal))
    gvol = defaultdict(lambda: defaultdict(Decimal))
    gpts = defaultdict(lambda: defaultdict(Decimal))

    period_fn = to_period_day if period == "day" else OmniClient.to_week_label
    ttl = 0 if force else 3600

    all_transfers, all_trades, all_points = await asyncio.gather(
        gather_accs(accs, lambda acc: sync_raw(acc, "/transfers", ttl)),
        gather_accs(accs, lambda acc: sync_raw(acc, "/trades", ttl)),
        gather_accs(accs, lambda acc: sync_points(acc, ttl)),
    )
    for acc, transfers, trades, points in zip(accs, all_transfers, all_trades, all_points):
        transfers = [t for t in transfers if t["status"] == "confirmed"]
        transfers = [t for t in transfers if t["transfer_type"] in ("funding", "realized_pnl")]
        trades = [t for t in trades if t["status"] == "confirmed"]

        for p in points:
            week = period_fn(p.start_window)
            gpts[week][acc.name] = p.total_points

        for t in transfers:
            p = period_fn(datetime.fromisoformat(t["created_at"]))
            gpnl[p][acc.name] += Decimal(t["qty"])

        for t in trades:
            p = period_fn(datetime.fromisoformat(t["created_at"]))
            usd_value = Decimal(t["price"]) * Decimal(t["qty"])
            gvol[p][acc.name] += usd_value
            gcnt[p][acc.name] += 1

    all_periods = sorted(gpnl.keys() | gvol.keys() | gpts.keys())
    periods_to_show = parse_filter(filter_period, all_periods)
    all_names = [x.name for x in accs]

    periods_data: dict[str, list[PeriodRow]] = {}
    for p in all_periods:
        acc_names = [
            n for n in all_names if n in (gpnl[p].keys() | gvol[p].keys() | gpts[p].keys())
        ]
        rows = []
        for acc_name in acc_names:
            cnt = gcnt[p][acc_name] or 0
            pnl = gpnl[p][acc_name] or Decimal(0)
            vol = gvol[p][acc_name] or Decimal(0)
            pts = gpts[p][acc_name] or Decimal(0)
            rows.append(PeriodRow(acc_name, cnt, vol, -pnl, pts, Decimal(0)))
        periods_data[p] = rows

    render_stats(periods_data, periods_to_show, fees=False, points_fmt="{:,.2f}")


def setup_competition_cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--join", action="store_true", help=argparse.SUPPRESS)


CompetitionRow = tuple[OmniClient, OmniCompetitionStatus | None, str | None]


def _print_competition_summary(status: OmniCompetitionStatus | None) -> None:
    if status is None:
        print("No Omni competition status available.")
        return

    if not status.ongoing:
        print(
            f"No active Omni competition. Last/next window: "
            f"{status.start_time:%Y-%m-%d %H:%M UTC} → {status.end_time:%Y-%m-%d %H:%M UTC}."
        )
        return

    print(
        f"Omni competition: {status.start_time:%Y-%m-%d} → {status.end_time:%Y-%m-%d} UTC · "
        f"min volume ${status.volume_threshold:,.0f}"
    )


def _competition_status_table(rows: list[CompetitionRow]) -> None:
    def metric(value: Decimal | None, rank: int | None, spec: str, suffix: str = "") -> str | None:
        if value is None:
            return None

        result = f"{format(value, spec)}{suffix}"
        return f"{result} (#{rank})" if rank is not None else result

    first_status = next((status for _acc, status, _error in rows if status is not None), None)
    _print_competition_summary(first_status)

    show_pnl = any(s and s.user and s.user.pnl_total is not None for _, s, _ in rows)
    show_roi = any(s and s.user and s.user.roi_total is not None for _, s, _ in rows)
    columns = [
        Column("Account", justify="left"),
        Column("Status", justify="left"),
        Column("Volume"),
    ]
    if show_pnl:
        columns.append(Column("PnL"))
    if show_roi:
        columns.append(Column("ROI"))

    tbl = AutoTable(*columns)

    for acc, status, error in rows:
        user = status.user if status else None
        volume = user.volume_total if user and user.volume_total is not None else Decimal(0)
        eligible = bool(status is not None and volume >= status.volume_threshold)
        if error:
            state = "error"
        elif eligible:
            state = "eligible"
        elif user:
            state = "joined"
        else:
            state = "not joined"

        values = [
            acc.name,
            state,
            metric(volume, user.volume_rank, ",.0f") if user else None,
        ]
        if show_pnl:
            values.append(metric(user.pnl_total, user.pnl_rank, ",.2f") if user else None)
        if show_roi:
            values.append(metric(user.roi_total, user.roi_rank, ".2f", "%") if user else None)

        tbl.add_row(*values)

    tbl.print()


async def print_competition_hint(accs: list[OmniClient]) -> None:
    if not accs:
        return

    try:
        status = await accs[0].competition_status()
    except ApiError:
        return

    if status.ongoing:
        print("Omni competition is active. Run `uv run apps/omni.py competition` to check or join.")


async def _load_competition_rows(accs: list[OmniClient]) -> list[CompetitionRow]:
    async def row(acc: OmniClient):
        try:
            return acc, await acc.competition_status(), None
        except ApiError as e:
            return acc, None, str(e)

    return await gather_accs(accs, row)


async def run_competition(accs: list[OmniClient], *, auto_join: bool = False) -> None:
    rows = await _load_competition_rows(accs)
    _competition_status_table(rows)

    pending = [row for row in rows if row[1] is not None and row[1].ongoing and row[1].user is None]
    if not pending:
        return

    count = len(pending)
    account_label = "account" if count == 1 else "accounts"
    if not auto_join and not confirm(f"Join competition with {count} {account_label}?"):
        return

    async def join(row: CompetitionRow) -> CompetitionRow:
        acc, _status, _error = row
        try:
            await acc.competition_opt_in()
            status = await acc.competition_status()
            return acc, status, None
        except ApiError as e:
            return acc, None, str(e)

    updates = {row[0].name: row for row in await gather_accs(pending, join)}
    rows = [updates.get(row[0].name, row) for row in rows]
    print()
    _competition_status_table(rows)


# MARK: VAR airdrop terms

TERMS_URL = "https://docs.variational.io/token/airdrop-terms-and-conditions"
PRIVACY_URL = "https://docs.variational.io/token/airdrop-privacy-policy"

# The acknowledgement Omni shows before signing, word for word: the signed message refers to it.
TERMS_ACKNOWLEDGEMENT = (
    "I have read, understood and agreed to (i) the Airdrop Terms, including the binding "
    "individual arbitration and class action waiver; and (ii) the Privacy Policy.",
    "I am 18 or older, I am not a Prohibited Person (including a U.S. person or Canadian person) "
    "and I am not located in, resident in or a citizen of any Restricted Jurisdiction (each as "
    "defined in the Airdrop Terms). I am registering only for myself (or, if I am registering on "
    "behalf of an entity, I am authorised to bind that entity to the Airdrop Terms), and I will "
    "not use a VPN or other means to hide my location, or use multiple wallets, to register.",
    "I have read and accepted the risks described in the Airdrop Terms. I understand that $VAR "
    "tokens (the “Tokens”) are not an investment, may lose all their value and may not be "
    "tradable, and that any Tokens will only be delivered to the wallet I register with.",
    "I understand that I must register by the Registration Deadline (as set out in the Airdrop "
    "Terms), failing which I will forfeit any allocation. Additionally, I understand and "
    "acknowledge that I may be required to complete an identity verification (KYC) process, "
    "failing which I will not receive any Tokens, and that I am responsible for my own taxes and "
    "wallet security.",
)


def setup_terms_cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sign",
        nargs="?",
        const="",
        metavar="NAME",
        help="read and sign the terms with one account, picked from a list without NAME",
    )


def pick_account(accs: list[OmniClient]) -> OmniClient:
    if len(accs) == 1:
        return accs[0]

    for i, acc in enumerate(accs, 1):
        print(f"{i:>3}  {acc.name}  {short_addr(acc.address)}")
    choice = ask("Account number to sign with: ")
    if not choice.isdecimal() or not 1 <= int(choice) <= len(accs):
        raise AppError("No account selected")
    return accs[int(choice) - 1]


async def check_terms(acc: OmniClient) -> tuple[str, datetime | None]:
    if not await acc.registered():
        return "not registered", None
    at = (await acc.terms_status()).signed_at
    return "signed" if at else "not signed", at


async def print_terms(accs: list[OmniClient]) -> None:
    async def row(acc: OmniClient) -> tuple[str, datetime | None]:
        try:
            return await check_terms(acc)
        except ApiError:
            return "error", None

    tbl = AutoTable(
        Column("Account", justify="left"),
        Column("VAR terms", justify="left"),
        Column("Signed at", justify="left"),
    )
    for acc, (state, at) in zip(accs, await gather_accs(accs, row), strict=True):
        tbl.add_row(acc.name, state, f"{at.astimezone():%Y-%m-%d %H:%M}" if at else None)
    tbl.print()


async def sign_terms(acc: OmniClient) -> tuple[str, datetime | None]:
    state, at = await check_terms(acc)
    if state == "not registered":
        print(f"{acc.name} is not registered on Omni.")
        return state, None
    if at:
        print(f"{acc.name} has already signed the VAR airdrop terms.")
        return "already signed", at

    message, nonce = await acc.terms_message()
    print(f"VAR Airdrop Program Terms: {TERMS_URL}\nPrivacy Policy: {PRIVACY_URL}\n")
    print("By signing you confirm each statement:\n")
    print("\n".join(f"- {x}" for x in TERMS_ACKNOWLEDGEMENT))
    print(f"\nMessage to sign:\n\n{message}\n")
    if not confirm(f"Agree and sign with {acc.name} ({short_addr(acc.address)})?"):
        print("Not signed.")
        return "declined", None

    await acc.accept_terms(message, nonce)
    at = (await acc.terms_status()).signed_at
    if not at:
        raise AppError(f"Omni did not record the signature of {acc.name}")
    print(f"Signed with {acc.name}.")
    return "signed", at


# MARK: Main


async def main():
    cli = await create_cli(
        "omni",
        "configs/omni.toml",
        ["privkey", "captcha_key"],
        custom_commands={
            "competition": setup_competition_cli,
            "terms": setup_terms_cli,
        },
    )
    cfg = OmniConfig.load(cli.config)
    if key := cfg.captcha_key.get_secret_value():
        os.environ["CAPTCHA_KEY"] = key

    all_accs, act_accs = await setup_app(cli, cfg, OmniClient.from_config)

    match cli.command:
        case "info":
            await print_info(all_accs)
            await print_competition_hint(all_accs)
        case "stats":
            await print_stats(all_accs, period=cli.group, filter_period=cli.filter, force=cli.force)
        case "close":
            await close_all(act_accs)
        case "trade":
            await run_strategy(cfg, act_accs, cli.pool, cycles=cli.cycles)
        case "positions":
            await print_positions(act_accs)
        case "competition":
            await run_competition(all_accs, auto_join=cli.join)
        case "terms" if cli.sign is not None:
            accounts = select_account(all_accs, act_accs, cli.sign or None)
            await sign_terms(pick_account(accounts))
        case "terms":
            await print_terms(all_accs)
        case "deposit":
            accounts = select_account(all_accs, act_accs, cli.account)
            await run_deposits(accounts, cfg)
        case "withdraw":
            accounts = select_account(all_accs, act_accs, cli.account)
            await run_withdrawals(
                accounts,
                cfg,
                withdraw_full=cli.full,
                quantity=cli.quantity,
            )


if __name__ == "__main__":
    run_app(main())
