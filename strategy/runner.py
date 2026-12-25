# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Small plans, fewer surprises
import asyncio
import os
import random
from collections.abc import Sequence
from decimal import Decimal
from itertools import batched

from rich import print as rprint
from rich.box import SIMPLE
from rich.table import Table

from lib import telegram as tg
from lib import telemetry, utils
from lib.errors import AppError
from lib.logger import logger

from .cycle import CycleBudget, DeltaStrategy
from .models import AppConfig, Position, TradeConfig, TradingClient
from .symbols import ensure_exchange_symbols, unique_exchange_clients


def _env_enabled(name: str) -> bool:
    return (os.environ.get(name) or "").lower() in ("1", "true", "yes", "on")


async def print_positions(accs: Sequence[TradingClient]) -> None:
    all_pos, all_bal = await asyncio.gather(
        asyncio.gather(*[a.positions() for a in accs], return_exceptions=True),
        asyncio.gather(*[a.balance() for a in accs], return_exceptions=True),
    )

    entries: list[tuple[str, Position]] = []
    balances: dict[str, Decimal] = {}
    for acc, pos_res, bal_res in zip(accs, all_pos, all_bal):
        if not isinstance(pos_res, BaseException):
            for pos in pos_res:
                entries.append((acc.name, pos))
        if not isinstance(bal_res, BaseException):
            balances[acc.name] = bal_res

    if not entries:
        logger.info("No active positions")
        return

    acc_map = {a.name: a for a in accs}
    acc_sym_pairs = list(dict.fromkeys((acc_name, pos.symbol) for acc_name, pos in entries))

    # A mark is market data, identical for every account on one venue, so a pool that mixes
    # venues needs one quote per (exchange, symbol) - not per account, which would multiply the
    # same request by the number of accounts holding it. It also keeps both legs of a hedged pair
    # on one quote, so they go stale together and the pair never reads as net long or short.
    price_accs: dict[tuple[str, str], TradingClient] = {}
    for acc_name, symbol in acc_sym_pairs:
        price_accs.setdefault((acc_map[acc_name].exchange, symbol), acc_map[acc_name])

    prices_raw = await asyncio.gather(
        *[acc.get_price(symbol) for (_, symbol), acc in price_accs.items()], return_exceptions=True
    )
    prices: dict[tuple[str, str], Decimal] = {}
    for (exchange, symbol), p in zip(price_accs, prices_raw):
        if isinstance(p, BaseException):
            logger.warning(f"{exchange}: no mark price for {symbol}: {p}")
            continue  # the rows on that market show their entry price, flagged as n/a

        prices[(exchange, symbol)] = p

    lev_raw = await asyncio.gather(
        *[acc_map[a].get_leverage(s) for a, s in acc_sym_pairs], return_exceptions=True
    )
    leverages: dict[tuple[str, str], int | None] = {}
    for (a, s), lev in zip(acc_sym_pairs, lev_raw):
        if not isinstance(lev, BaseException):
            leverages[(a, s)] = lev  # None for clients that don't support it

    acc_mm: dict[str, Decimal] = {}
    acc_pnl: dict[str, Decimal] = {}

    rows = []
    total_pnl = Decimal(0)
    total_value = Decimal(0)
    total_entry_cost = Decimal(0)
    for acc_name, pos in entries:
        quote = prices.get((acc_map[acc_name].exchange, pos.symbol))
        stale = quote is None  # no quote: value the row at its entry and say so in the table
        mark = pos.entry_price if quote is None else quote
        sign = Decimal(1) if pos.side == "bid" else Decimal(-1)
        signed_qty = pos.size * sign
        entry_cost = pos.size * pos.entry_price
        pnl = (pos.size * mark - entry_cost) * sign
        roi = pnl / entry_cost if entry_cost else Decimal(0)
        value = pos.size * mark
        lev = leverages.get((acc_name, pos.symbol))
        mm = value / (lev * 2) if lev else None

        if mm is not None:
            acc_mm[acc_name] = acc_mm.get(acc_name, Decimal(0)) + mm
        acc_pnl[acc_name] = acc_pnl.get(acc_name, Decimal(0)) + pnl
        total_pnl += pnl
        total_value += value
        total_entry_cost += entry_cost
        row = (acc_name, pos.symbol, signed_qty, pos.entry_price, mark, value, pnl, roi, stale)
        rows.append(row)

    tc = "green" if total_pnl >= 0 else "red"
    total_roi = total_pnl / total_entry_cost if total_entry_cost else Decimal(0)
    trc = "green" if total_roi >= 0 else "red"

    tbl = Table(box=SIMPLE, show_footer=True)
    tbl.add_column("Account", justify="left")
    tbl.add_column("Symbol", justify="left")
    tbl.add_column("Qty", justify="right")
    tbl.add_column("Entry", justify="right")
    tbl.add_column("Mark", justify="right")
    total_bal = sum(balances.get(a.name, Decimal(0)) for a in {a.name: a for a in accs}.values())
    tbl.add_column("Value", justify="right", footer=f"{total_value:,.2f}")
    tbl.add_column("PnL", justify="right", footer=f"[{tc}]{total_pnl:+,.2f}[/{tc}]")
    tbl.add_column("ROI", justify="right", footer=f"[{trc}]{total_roi:+.2%}[/{trc}]")
    tbl.add_column("Balance", justify="right", footer=f"{total_bal:,.2f}")
    tbl.add_column("MM%", justify="right")

    seen_accs: set[str] = set()
    for acc_name, symbol, signed_qty, entry, mark, value, pnl, roi, stale in rows:
        first = acc_name not in seen_accs
        seen_accs.add(acc_name)

        equity = balances.get(acc_name, Decimal(0)) + acc_pnl.get(acc_name, Decimal(0))
        raw_mm = acc_mm.get(acc_name)
        mm_usage = raw_mm / equity if (raw_mm is not None and equity) else None
        mmc = (
            "red"
            if mm_usage and mm_usage > Decimal("0.8")
            else "yellow"
            if mm_usage and mm_usage > Decimal("0.5")
            else "green"
        )

        c = "green" if pnl >= 0 else "red"
        qc = "green" if signed_qty >= 0 else "red"
        tbl.add_row(
            acc_name,
            symbol,
            f"[{qc}]{signed_qty:+.4f}[/{qc}]",
            f"{entry:,.2f}",
            # Without a quote the row is valued at entry, so its mark, P/L and ROI are unknown
            # rather than zero: showing them as numbers would read as a flat live position.
            "n/a" if stale else f"{mark:,.2f}",
            f"{value:,.2f}",
            "n/a" if stale else f"[{c}]{pnl:+,.2f}[/{c}]",
            "n/a" if stale else f"[{c}]{roi:+.2%}[/{c}]",
            f"{balances.get(acc_name, Decimal(0)):,.2f}" if first else "-",
            (f"[{mmc}]{mm_usage:.1%}[/{mmc}]" if mm_usage is not None else "n/a") if first else "-",
        )

    rprint(tbl)


async def close_all(clients: Sequence[TradingClient]) -> None:
    """Cancel all orders and close all positions. Used by the CLI close command."""
    for client in clients:
        count1 = await client.cancel_all_orders()
        count2 = await client.close_all_positions()
        logger.info(f"{client.name}: Canceled {count1} orders, closed {count2} positions")


# MARK: Groups


async def _check_accounts(accs: Sequence[TradingClient]) -> None:
    rs = await asyncio.gather(*[a.registered() for a in accs], return_exceptions=True)
    failed = [a.name for a, r in zip(accs, rs) if isinstance(r, Exception) or r is False]
    if failed:
        raise AppError(f"Not registered: {', '.join(failed)}")


async def _check_symbols(cfg: TradeConfig, accs: Sequence[TradingClient]) -> None:
    # Canonical names come from every venue in the pool, not only the first account's: a market
    # paused on one venue is still listed by the other. The same one-account-per-exchange set is
    # used here and by the ensure_exchange_symbols check below.
    venues = unique_exchange_clients(accs)
    results = await asyncio.gather(*[acc.get_symbols() for acc in venues], return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, Exception):
            raise result

    broken = [f"{a.exchange}: {r}" for a, r in zip(venues, results) if isinstance(r, Exception)]
    if broken:
        raise AppError(f"Cannot list markets: {'; '.join(broken)}")

    # One configured spelling has to work on every venue. A name every venue lists verbatim is
    # kept, so a venue listing two markets that differ only by case trades the one configured.
    # Any other name is resolved through the map: a verbatim match on one venue must not keep a
    # casing the next venue rejects (some clients match case-sensitively, others such as N1 and
    # Rise accept any). First listing wins a casefold collision, deliberately: Lighter sorts
    # get_symbols by 24h volume, so that is the busier market of the two.
    listings = [r for r in results if not isinstance(r, BaseException)]
    canonical: dict[str, str] = {}
    for listing in listings:
        for symbol in listing:
            canonical.setdefault(symbol.casefold(), symbol)

    symbols = [
        symbol if all(symbol in x for x in listings) else canonical.get(symbol.casefold(), symbol)
        for symbol in cfg.symbols
    ]
    unlisted: set[tuple[str, str]] = set()

    async def symbol_exists(acc: TradingClient, symbol: str) -> bool:
        # The market list needs no quote, so markets closed for their trading hours pass too.
        if symbol in await acc.get_symbols():
            return True

        await acc.get_lot_size(symbol)  # symbols a client resolves without listing them
        unlisted.add((acc.exchange, symbol))
        return True

    await ensure_exchange_symbols(accs, symbols, symbol_exists)
    if unlisted:  # e.g. paused on that venue: cycles skip it, so the pool can sit idle on it
        pairs = ", ".join(f"{exchange} {symbol}" for exchange, symbol in sorted(unlisted))
        logger.warning(f"Not listed as active, may be untradeable: {pairs}")

    cfg.symbols = symbols


async def _run_group(
    cfg: TradeConfig,
    name: str,
    accs: Sequence[TradingClient],
    stop_event: asyncio.Event,
    stagger: float = 0,
    budget: CycleBudget | None = None,
) -> None:
    strategy = DeltaStrategy(cfg, accs, stop_event=stop_event, budget=budget)
    with logger.contextualize(group=name):
        await asyncio.sleep(stagger) if stagger else None
        logger.info(f"Starting group with accounts: {', '.join(a.name for a in accs)}")
        await strategy.run()  # all exceptions should be handled inside run()


def _check_cfg(cfg: TradeConfig, accs: Sequence[TradingClient]):
    n = len(accs)

    if cfg.trade_size_usd is None and cfg.trade_size_pct is None:
        raise AppError("either trade_size_usd or trade_size_pct must be specified in config")
    if cfg.trade_size_usd is not None and cfg.trade_size_pct is not None:
        raise AppError("trade_size_usd and trade_size_pct are mutually exclusive")

    if n < 2:
        raise AppError(f"At least 2 accounts are required for trading, got {n}")

    part_opts = cfg.part_delay or cfg.part_size_jitter or cfg.hedge_split_jitter
    if part_opts and cfg.trade_parts_max < 2:
        logger.warning("part_delay / part_size_jitter / hedge_split_jitter need trade_parts >= 2")

    if cfg.symbols_per_trade > 1 and len(cfg.symbols) != cfg.symbols_per_trade:
        raise AppError(
            f"symbols_per_trade={cfg.symbols_per_trade} requires exactly "
            f"{cfg.symbols_per_trade} symbols, got {len(cfg.symbols)}"
        )

    if cfg.long_exchange is not None:
        venues = list(dict.fromkeys(a.exchange for a in accs))
        if cfg.long_exchange not in venues:
            raise AppError(
                f"long_exchange={cfg.long_exchange} matches no account here: {', '.join(venues)}"
            )
        # calc_symbol_sizes gives half the symbols the opposite side, which would put both venues
        # on both sides of the basket and lose the boost on the symbols that flipped.
        if cfg.symbols_per_trade > 1:
            raise AppError(
                f"long_exchange requires symbols_per_trade=1, got {cfg.symbols_per_trade}"
            )
        # Accounts come in pairs, one leg on long_exchange and one elsewhere. Sizing is half per
        # leg, so any other shape would plan a directional basket; it is refused here, before any
        # account is touched.
        for pair in batched(accs, 2):
            if len(pair) != 2 or [a.exchange for a in pair].count(cfg.long_exchange) != 1:
                legs = ", ".join(f"{a.name} ({a.exchange})" for a in pair)
                raise AppError(
                    f"long_exchange={cfg.long_exchange} needs one leg there and one elsewhere "
                    f"per pair, got {legs}"
                )
        # Each pair is one group, in config order and never regrouped (the config refuses
        # regroup_interval), so legs of different wallets never trade together.
        cfg.group_size = 2 if n > 2 else None
        return cfg, accs

    if cfg.group_size is None and n > 5:
        raise AppError("Single-group mode supports up to 5 enabled accounts")

    if cfg.group_size is not None and n % cfg.group_size != 0:
        raise AppError(f"{n} enabled accounts is not divisible by group_size={cfg.group_size}")

    if cfg.group_size is not None and cfg.first_as_prime:
        cfg.first_as_prime = False
        logger.warning("group_size is set, ignoring first_as_prime=true")

    return cfg, accs


async def _balance_sorted(accs: Sequence[TradingClient]) -> list[TradingClient]:
    rs = await asyncio.gather(*[a.balance() for a in accs])
    pairs = [(acc, bal) for acc, bal in zip(accs, rs)]
    pairs.sort(key=lambda x: x[1])
    return [acc for acc, _ in pairs]


async def _prepare_groups(cfg: TradeConfig, accs: Sequence[TradingClient]) -> None:
    _check_cfg(cfg, accs)
    await _check_accounts(accs)
    await _check_symbols(cfg, accs)


def _track_trade_started(cfg: TradeConfig, accs: Sequence[TradingClient]) -> None:
    props = {
        "account_count": len(accs),
        "symbols_count": len(cfg.symbols),
        "symbols_per_trade": cfg.symbols_per_trade,
        "trade_size_mode": "pct" if cfg.trade_size_pct is not None else "usd",
        "market_hours": cfg.market_hours.value,
        "use_limit": cfg.use_limit,
        "limit_wait_retries": cfg.limit_wait_retries,
        "limit_market_fallback": cfg.limit_market_fallback,
        "entry_gate_enabled": cfg.max_entry_spread_pct is not None,
        "entry_gate_wait": int(cfg.entry_gate_wait),
        "entry_gate_poll": int(cfg.entry_gate_poll),
        "group_mode": cfg.group_size is not None,
        "group_enabled": cfg.group_size is not None,
        "group_size": cfg.group_size,
        "regroup_interval": cfg.regroup_interval is not None,
        "regroup_enabled": cfg.regroup_interval is not None,
        "first_as_prime": cfg.first_as_prime,
        "max_failures_enabled": cfg.max_failures > 0,
        "telegram_enabled": tg.enabled(),
        "log_file_enabled": _env_enabled("DF_LOG_FILE"),
    }
    telemetry.track("trade_started", props)


async def _run_groups(
    cfg: TradeConfig, accs: Sequence[TradingClient], budget: CycleBudget | None = None
) -> None:
    budget = budget if budget is not None else CycleBudget()
    if not cfg.group_size:  # Single group mode, no regrouping
        return await DeltaStrategy(cfg, accs, budget=budget).run()

    while not budget.is_spent():  # the groups share one budget, so a spent one ends the whole run
        tasks: list[asyncio.Task] = []
        stop_event = asyncio.Event()
        try:
            print("-" * 60)
            # sort by balance only if regrouping requested - otherwise keep config order
            accs = await _balance_sorted(accs) if cfg.regroup_interval else accs
            grps = [list(g) for g in batched(accs, cfg.group_size)]
            logger.info(f"Running trading with {len(grps)} groups ({len(accs)} accounts)")

            for i, grp_accounts in enumerate(grps):
                stagger = i * random.uniform(10, 30)
                name = f"{i + 1:02d}"
                coro = _run_group(cfg, name, grp_accounts, stop_event, stagger, budget)
                tasks.append(asyncio.create_task(coro, name=f"delta-{name}"))

            if cfg.regroup_interval is None:  # run until manually stopped
                await asyncio.gather(*tasks, return_exceptions=True)
                return

            try:  # a spent budget ends the run, which can come before the next regroup
                await utils.interruptible_sleep(cfg.regroup_interval, budget.spent_event)
            except asyncio.CancelledError:
                if not budget.is_spent():
                    raise

            stop_event.set()

            limit_wait = cfg.limit_wait_budget if cfg.use_limit else 0
            limit_wait *= cfg.symbols_per_trade * cfg.order_rounds_max
            max_wait = limit_wait + int(cfg.trade_duration.max) + 60
            await utils.gather_cancel(tasks, max_wait)
        finally:
            stop_event.set()
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def run_groups(
    cfg: TradeConfig, accs: Sequence[TradingClient], *, cycles: int | None = None
) -> None:
    """Run one strategy, preserving the legacy runner API."""
    await _prepare_groups(cfg, accs)
    tg.start()
    _track_trade_started(cfg, accs)
    await _run_groups(cfg, accs, CycleBudget(cycles))


def select_strategy[T: TradingClient](
    cfg: AppConfig, accs: Sequence[T], pool_name: str | None
) -> tuple[TradeConfig, list[T]]:
    """Resolve the one strategy selected for this process."""
    if not cfg.pools:
        if pool_name is not None:
            raise AppError("This config has no named pools")
        assert cfg.strategy is not None
        return cfg.strategy, list(accs)

    available = ", ".join(cfg.pools)
    if pool_name is None:
        raise AppError(f"Select a pool: {available}")

    pool = cfg.pools.get(pool_name)
    if pool is None:
        raise AppError(f"Unknown pool '{pool_name}'. Available: {available}")

    clients = {account.name: account for account in accs}
    pool_accs = [clients[name] for name in pool.accounts if name in clients]
    return pool, pool_accs


async def run_strategy(
    cfg: AppConfig,
    accs: Sequence[TradingClient],
    pool_name: str | None,
    *,
    cycles: int | None = None,
) -> None:
    """Resolve and run one legacy strategy or named pool."""
    strategy, strategy_accs = select_strategy(cfg, accs, pool_name)
    await run_groups(strategy, strategy_accs, cycles=cycles)
