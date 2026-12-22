# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Small plans, fewer surprises
import asyncio
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import NamedTuple, Protocol

from lib.errors import AppError
from lib.logger import logger
from lib.table import AutoTable, Column
from lib.utils import confirm, format_duration

from .deposit import DepositConfig, balance_target

WITHDRAWAL_START_DELAY_SEC = 1.5


class WithdrawalClient(Protocol):
    name: str

    async def withdrawal_info(self) -> "WithdrawalInfo": ...

    async def withdraw(self, amount: Decimal) -> str: ...


class WithdrawalNetwork(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def chain_id(self) -> int | None: ...


class WithdrawalToken(Protocol):
    @property
    def symbol(self) -> str: ...

    @property
    def decimals(self) -> int: ...


@dataclass(frozen=True)
class WithdrawalInfo:
    exchange: str
    network: WithdrawalNetwork
    token: WithdrawalToken
    balance: Decimal
    available: Decimal
    unavailable: str | None = None
    fee: Decimal = Decimal(0)
    # The account pays the amount and the wallet receives it less the fee; otherwise the fee is
    # charged on top and the wallet receives the full amount.
    fee_included: bool = False
    min_amount: Decimal = Decimal(0)
    note: str | None = None


class WithdrawalStatus(NamedTuple):
    text: str
    problem: bool


@dataclass(frozen=True)
class WithdrawalPlanItem[T: WithdrawalClient]:
    account: T
    target: Decimal | None
    balance: Decimal
    available: Decimal
    fee: Decimal
    amount: Decimal
    status: WithdrawalStatus
    fee_included: bool = False

    @property
    def after(self) -> Decimal:
        if self.amount <= 0:
            return self.balance
        return self.balance - withdrawal_debit(self.amount, self.fee, self.fee_included)


def withdrawal_amount(amount: Decimal, decimals: int) -> Decimal:
    amount = amount.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_FLOOR)
    if amount <= 0:
        raise ValueError("Withdrawal amount must be positive")
    return amount


def withdrawal_debit(amount: Decimal, fee: Decimal, fee_included: bool = False) -> Decimal:
    """What the exchange balance loses for a withdrawal of `amount`."""
    return amount if fee_included else amount + fee


def withdrawal_limit(
    balance: Decimal,
    available: Decimal,
    fee: Decimal = Decimal(0),
    *,
    fee_included: bool = False,
) -> Decimal:
    balance -= Decimal(0) if fee_included else fee
    return min(max(available, Decimal(0)), max(balance, Decimal(0)))


def _make_plan[T: WithdrawalClient](
    account: T,
    info: WithdrawalInfo,
    target: Decimal | None,
    minimum: Decimal,
    quantity: Decimal | None = None,
) -> WithdrawalPlanItem[T]:
    available = withdrawal_limit(
        info.balance, info.available, info.fee, fee_included=info.fee_included
    )
    minimum = max(minimum, info.min_amount)

    def item(amount: Decimal, text: str, problem: bool = False) -> WithdrawalPlanItem[T]:
        return WithdrawalPlanItem(
            account,
            target,
            info.balance,
            available,
            info.fee,
            amount,
            WithdrawalStatus(text, problem),
            info.fee_included,
        )

    if info.unavailable:
        return item(Decimal(0), info.unavailable, True)

    if target is not None and info.balance <= target:
        return item(Decimal(0), "target reached")

    # The balance keeps the target after the whole debit, fee included.
    fee_on_top = Decimal(0) if info.fee_included else info.fee
    requested = available if target is None else min(info.balance - target - fee_on_top, available)
    if quantity is not None:
        if quantity > available:
            return item(Decimal(0), f"safe amount <${quantity:,.2f}")
        requested = quantity
    if target is not None and info.balance - target < minimum:
        return item(Decimal(0), "gap below minimum")

    if available <= 0:
        return item(Decimal(0), "nothing to withdraw")

    if requested < minimum:
        return item(Decimal(0), f"safe amount <${minimum:,.2f}")

    amount = withdrawal_amount(requested, info.token.decimals)
    if info.fee_included and amount <= info.fee:
        return item(Decimal(0), f"safe amount ≤ ${info.fee:,.2f} fee")

    return item(amount, "withdraw")


def _target_label(cfg: DepositConfig) -> str:
    assert cfg.balance_target is not None
    spread = cfg.balance_target * cfg.balance_target_jitter_pct / 100
    if not spread:
        return f"${cfg.balance_target:,.2f}"
    return f"${cfg.balance_target - spread:,.2f}–${cfg.balance_target + spread:,.2f}"


async def run_withdrawals[T: WithdrawalClient](
    accounts: list[T],
    cfg: DepositConfig,
    *,
    withdraw_full: bool = False,
    quantity: Decimal | None = None,
) -> None:
    if quantity is not None:
        if quantity <= 0:
            raise AppError("Withdrawal quantity must be positive")
        withdraw_full = True
    if not withdraw_full and cfg.balance_target is None:
        raise AppError("Set balance_target in config")
    if not accounts:
        logger.info("No accounts configured for withdrawal")
        return

    rows = []
    asset = None
    for account in accounts:
        info = await account.withdrawal_info()
        asset = asset or info
        target = None if withdraw_full else balance_target(cfg)
        rows.append(_make_plan(account, info, target, cfg.deposit_min_amount, quantity))

    assert asset is not None
    network = asset.network.name.title()
    delay = format_duration(cfg.balance_transfer_delay.min)
    if cfg.balance_transfer_delay.min != cfg.balance_transfer_delay.max:
        delay += f"–{format_duration(cfg.balance_transfer_delay.max)}"

    if asset.network.chain_id is not None:
        network += f" ({asset.network.chain_id})"
    minimum = max(cfg.deposit_min_amount, asset.min_amount)
    fee = f"${asset.fee:,.2f}" + (" from amount" if asset.fee_included else "")

    print(f"Network: {network}, token: {asset.token.symbol}")
    if asset.note:
        print(asset.note)
    if quantity is not None:
        print(f"Withdrawal: ${quantity:,.2f} per account, minimum: ${minimum:,.2f}, fee: {fee}")
    elif withdraw_full:
        print(f"Withdrawal: full balance, minimum: ${minimum:,.2f}, fee: {fee}, delay: {delay}")
    else:
        print(
            f"Balance target: {_target_label(cfg)}, minimum: ${minimum:,.2f}, "
            f"fee: {fee}, delay: {delay}"
        )
    print()

    columns = [Column("Account", justify="left")]
    if not withdraw_full:
        columns.append(Column("Target", "${:,.2f}"))
    columns.extend(
        [
            Column(asset.exchange, "${:,.2f}"),
            Column("Withdraw", "${:,.2f}", total=sum),
            Column("After", "${:,.2f}"),
            Column("Status", justify="left"),
        ]
    )
    tbl = AutoTable(*columns)
    for row in rows:
        color = "yellow" if row.status.problem else "green"
        status = f"[{color}]{row.status.text}[/{color}]"
        values = [row.account.name]
        if not withdraw_full:
            values.append(row.target)
        values.extend([row.balance, row.amount, row.after])
        values.append(status)
        tbl.add_row(*values)

    tbl.print()
    plan = [row for row in rows if row.amount > 0]
    blocked = [row for row in rows if row.status.text.startswith("open ")]
    if blocked:
        objects = []
        if any("positions" in row.status.text for row in blocked):
            objects.append("positions")
        if any("orders" in row.status.text for row in blocked):
            objects.append("orders")
        accounts = ", ".join(row.account.name for row in blocked)
        logger.warning(f"Close open {' and '.join(objects)} before withdrawing: {accounts}")
        if withdraw_full:
            return

    if not plan:
        if not blocked:
            logger.info("No withdrawals planned")
        return

    if not confirm("Execute withdrawal plan?"):
        logger.info("Withdrawal cancelled")
        return

    await asyncio.sleep(WITHDRAWAL_START_DELAY_SEC)
    print("-" * 60)
    for index, row in enumerate(plan):
        progress = f"{index + 1}/{len(plan)}"
        with logger.contextualize(progress=progress):
            await row.account.withdraw(row.amount)

        if index < len(plan) - 1:
            wait = cfg.balance_transfer_delay.sample()
            logger.info(f"Waiting {format_duration(wait)} before next withdrawal")
            await asyncio.sleep(wait)
