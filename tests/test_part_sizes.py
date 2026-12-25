import random
from decimal import Decimal
from typing import cast

import pytest

from strategy.cycle import DeltaStrategy
from strategy.models import TradeConfig, TradingClient
from strategy.trade import DeltaLeg, DeltaTrade, DeltaTradeSummary

LOT = Decimal("0.001")


class Acc:
    exchange = "sim"

    def __init__(self, name: str, min_usd: int = 10):
        self.name = name
        self.min_usd = Decimal(min_usd)

    async def get_min_trade_usd(self, symbol: str) -> Decimal:
        return self.min_usd


@pytest.fixture(autouse=True)
def seeded():
    random.seed(7)


def make_cfg(**kw) -> TradeConfig:
    base = {
        "symbols": ["BTC"],
        "trade_duration": {"min": "15m", "max": "20m"},
        "trade_cooldown": {"min": "3m", "max": "6m"},
    }
    return TradeConfig.model_validate(base | kw)


def strategy(**kw) -> DeltaStrategy:
    return DeltaStrategy(make_cfg(**kw), cast(list[TradingClient], [Acc("main"), Acc("h1")]))


def leg(name: str, side, usd: int, qty: str, balance: int = 10000, min_usd: int = 10) -> DeltaLeg:
    client = cast(TradingClient, Acc(name, min_usd))
    return DeltaLeg(client, side, Decimal(usd), Decimal(qty), Decimal(balance))


def big_trade(min_usd: int = 10) -> DeltaTrade:
    """182k on the lead against 100k + 82k."""
    lead = leg("main", "bid", 182000, "768.000", 19000, min_usd)
    rest = [
        leg("h1", "ask", 100000, "422.000", 11000, min_usd),
        leg("h2", "ask", 82000, "346.000", 9000, min_usd),
    ]
    return DeltaTrade("BTC", lead, rest, LOT)


# MARK: Entry parts


def test_jittered_parts_are_neutral_and_add_up_to_the_plan():
    for _ in range(200):
        trade = big_trade()
        parts = trade.split(5, 0.2, 0.3)

        assert len(parts) == 5
        assert len({p.lead.qty for p in parts}) > 1
        for p in parts:
            assert p.lead.qty == sum(x.qty for x in p.rest)
            assert all(x.qty > 0 and x.qty % LOT == 0 for x in p.legs)
        for i, planned in enumerate(trade.legs):
            assert sum(p.legs[i].qty for p in parts) == planned.qty
        assert all(p.lead.balance == trade.lead.balance for p in parts)


async def test_parts_range_is_drawn_every_cycle_and_respects_the_order_cap():
    count = {"min": 4, "max": 7}
    s = strategy(
        trade_parts=count, exit_parts=count, part_size_jitter=0.1, exit_size_jitter=0.1,
        max_order_usd=50000,
    )  # fmt: skip

    entries, exits = set(), set()
    for _ in range(200):
        trade = big_trade()
        [parts] = await s._fit_parts([trade])
        assert all(x.size_usd <= 50000 for p in parts for x in p.legs)

        weights = s._exit_weights([trade], opened=len(parts))
        assert all(182000 * w / sum(weights) <= 50000 for w in weights)
        entries.add(len(parts))
        exits.add(len(weights))

    assert entries == {4, 5, 6, 7} and exits == {4, 5, 6, 7}


async def test_order_cap_adds_parts_when_the_configured_count_is_too_small():
    s = strategy(trade_parts=1, max_order_usd=20000)
    [parts] = await s._fit_parts([big_trade()])

    assert len(parts) == 10  # 182k / 20k
    assert all(x.size_usd <= 20000 for p in parts for x in p.legs)
    assert len(s._exit_weights([big_trade()], opened=1)) == 10


# MARK: Exit parts


async def test_exit_parts_below_the_exchange_minimum_are_dropped():
    s = strategy(exit_parts=10)
    even = [Decimal(1)] * 10

    assert len(await s._fit_exit_min([big_trade(min_usd=10)], even)) == 10
    assert len(await s._fit_exit_min([big_trade(min_usd=20000)], even)) == 4  # h2: 82k / 20k
    assert len(await s._fit_exit_min([big_trade(min_usd=90000)], even)) == 1


# MARK: Stop-loss


def summary(**pnls: int) -> DeltaTradeSummary:
    return DeltaTradeSummary(
        symbol="BTC", total_pnl=Decimal(0), total_entry_cost=Decimal(1), combined_roi=Decimal(0),
        max_abs_leg_roi=Decimal(0), leg_count=3, open_leg_count=3, has_size_drift=False,
        roi_breach=False, healthy=True, leg_pnls={k: Decimal(v) for k, v in pnls.items()},
    )  # fmt: skip


def test_stop_loss_fires_on_any_account():
    s = strategy(stop_loss_pct=0.3)

    assert not s.stop_loss_hit([big_trade()], [summary(main=5000, h1=-2700, h2=-2699)])
    assert s.stop_loss_hit([big_trade()], [summary(main=5000, h1=-2300, h2=-2700)])


def test_stop_loss_adds_up_an_account_over_several_symbols():
    s = strategy(stop_loss_pct=0.3)
    half = summary(h2=-1350)

    assert not s.stop_loss_hit([big_trade()], [half])
    assert s.stop_loss_hit([big_trade(), big_trade()], [half, half])


def test_stop_loss_is_off_by_default():
    assert not strategy().stop_loss_hit([big_trade()], [summary(main=-18999)])


# MARK: Config


@pytest.mark.parametrize(
    "bad",
    [
        {"trade_parts": 0},
        {"trade_parts": 11},
        {"trade_parts": {"min": 7, "max": 4}},
        {"trade_parts": {"min": 4, "max": 11}},
        {"exit_parts": {"min": 4, "max": 21}},
        {"stop_loss_pct": 0},
    ],
)
def test_bad_values_are_refused(bad):
    with pytest.raises(ValueError):
        make_cfg(**bad)


def test_a_stop_waits_for_every_order_round():
    assert make_cfg(trade_parts=4).order_rounds_max == 8
    assert make_cfg(trade_parts=4, exit_parts={"min": 2, "max": 6}).order_rounds_max == 10
    assert make_cfg(max_order_usd=100).order_rounds_max == 40
