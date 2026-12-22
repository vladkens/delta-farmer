import re
from dataclasses import dataclass, field
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from lib.evm import EvmNetwork, EvmToken
from lib.models import DurationSec, TimeRange
from strategy import withdrawal as withdrawal_strategy
from strategy.deposit import DepositConfig
from strategy.withdrawal import WithdrawalInfo, run_withdrawals, withdrawal_limit

EVM = EvmNetwork("arbitrum", 42161, "https://rpc.test", {})
USDC = EvmToken("USDC", "0x0000000000000000000000000000000000000001", 6)


@dataclass(frozen=True)
class Solana:
    name: str = "solana"
    chain_id: int | None = None


@dataclass(frozen=True)
class SplToken:
    symbol: str = "USDC"
    decimals: int = 6


@dataclass
class Account:
    name: str
    info: WithdrawalInfo
    sent: list[Decimal] = field(default_factory=list)

    async def withdrawal_info(self) -> WithdrawalInfo:
        return self.info

    async def withdraw(self, amount: Decimal) -> str:
        self.sent.append(amount)
        return "withdrawal-id"


def info(balance: str, available: str | None = None, **fields) -> WithdrawalInfo:
    available = balance if available is None else available
    return WithdrawalInfo("Test", EVM, USDC, Decimal(balance), Decimal(available), **fields)


def config(target: int | None = None, minimum: int = 10) -> DepositConfig:
    return DepositConfig.model_construct(
        balance_target=None if target is None else Decimal(target),
        balance_target_jitter_pct=Decimal(0),
        deposit_min_amount=Decimal(minimum),
        balance_transfer_delay=TimeRange(min=DurationSec(30), max=DurationSec(30)),
    )


async def run(
    monkeypatch,
    account: Account,
    cfg: DepositConfig,
    *,
    full: bool = False,
    quantity: Decimal | None = None,
) -> None:
    monkeypatch.setattr(withdrawal_strategy, "confirm", Mock(return_value=True))
    monkeypatch.setattr(withdrawal_strategy.asyncio, "sleep", AsyncMock())
    await run_withdrawals([account], cfg, withdraw_full=full, quantity=quantity)


def test_fee_on_top_is_kept_out_of_the_limit():
    assert withdrawal_limit(Decimal(100), Decimal(100), Decimal(1)) == Decimal(99)
    assert withdrawal_limit(Decimal(100), Decimal(100), Decimal(1), fee_included=True) == 100
    assert withdrawal_limit(Decimal(100), Decimal(40), Decimal(1), fee_included=True) == 40


@pytest.mark.parametrize(
    ("fee_included", "full", "expected", "after"),
    [
        # The wallet receives the amount; the fee comes on top of it.
        (False, True, "99", "0"),
        (False, False, "49", "50"),
        # The wallet receives the amount less the fee.
        (True, True, "100", "0"),
        (True, False, "50", "50"),
    ],
    ids=["on-top-full", "on-top-target", "included-full", "included-target"],
)
async def test_plan_debits_the_fee_once(monkeypatch, capsys, fee_included, full, expected, after):
    account = Account("acc", info("100", fee=Decimal(1), fee_included=fee_included))

    await run(monkeypatch, account, config(None if full else 50), full=full)

    assert account.sent == [Decimal(expected)]
    row = next(line for line in capsys.readouterr().out.splitlines() if "acc" in line)
    assert re.findall(r"\$[\d,.]+", row)[-1] == f"${Decimal(after):,.2f}"


async def test_included_fee_must_leave_something_to_receive(monkeypatch, capsys):
    account = Account("acc", info("1", fee=Decimal(1), fee_included=True))

    await run(monkeypatch, account, config(minimum=0), full=True)

    assert account.sent == []
    assert "safe amount ≤ $1.00 fee" in capsys.readouterr().out


async def test_exchange_minimum_raises_the_configured_one(monkeypatch, capsys):
    account = Account("acc", info("3.5", min_amount=Decimal(4)))

    await run(monkeypatch, account, config(minimum=1), full=True)

    out = capsys.readouterr().out
    assert account.sent == []
    assert "minimum: $4.00" in out
    assert "safe amount <$4.00" in out


async def test_a_destination_without_chain_id_prints_only_its_name(monkeypatch, capsys):
    solana = WithdrawalInfo(
        "Test", Solana(), SplToken(), Decimal(20), Decimal(20), fee=Decimal(1), fee_included=True
    )
    account = Account("acc", solana)

    await run(monkeypatch, account, config(), full=True)

    out = capsys.readouterr().out
    assert "Network: Solana, token: USDC" in out
    assert "fee: $1.00 from amount" in out
    assert account.sent == [Decimal(20)]


@pytest.mark.parametrize(
    ("balance", "fee_included", "sent", "status"),
    [
        ("100", False, ["10"], "withdraw"),
        ("100", True, ["10"], "withdraw"),
        # The fee on top must still fit beside the amount.
        ("10.5", False, [], "safe amount <$10.00"),
        ("5", True, [], "safe amount <$10.00"),
    ],
    ids=["on-top", "included", "on-top-short", "included-short"],
)
async def test_quantity_withdraws_that_amount(
    monkeypatch, capsys, balance, fee_included, sent, status
):
    account = Account("acc", info(balance, fee=Decimal(1), fee_included=fee_included))

    await run(monkeypatch, account, config(minimum=0), quantity=Decimal(10))

    assert account.sent == [Decimal(x) for x in sent]
    assert status in capsys.readouterr().out
