# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License
# Wallet deduplication and status summary inspired by https://github.com/DontFoldBB/omni-signed
"""Check Omni VAR airdrop terms or review each account separately.

    uv run scripts/omni-terms.py check main
    uv run scripts/omni-terms.py check --all
    uv run scripts/omni-terms.py sign --all
    uv run scripts/omni-terms.py sign main mx01 -c configs/omni.toml

With --all, check includes disabled accounts and sign visits enabled accounts only.
Accounts run one at a time with balance_transfer_delay (default 2-4 minutes)
between live checks. Press Enter to skip the current wait.
Results are cached for one hour. Use --force to refresh selected wallets.
Sign always rechecks unsigned wallets. Both commands may log in automatically.
Each wallet is processed once using the first selected name and proxy.
Only sign if every statement applies to you. Omni prohibits registering
with multiple wallets. Press y to sign, n to skip, or Ctrl+C to stop.
"""

import argparse
import asyncio
import importlib
import os
import sys
import time
from collections import Counter
from datetime import datetime
from typing import Any, cast

from curl_cffi.requests import errors
from pydantic import ValidationError

from apps.omni import OmniConfig, check_terms, sign_terms
from clients.omni import OmniClient
from lib.errors import AppError
from lib.http import ApiError
from lib.table import AutoTable, Column
from lib.utils import format_duration, parse_eth_key, pickle_dump, pickle_load, short_addr

CACHE_TTL = 3600


def cached_status(path: str) -> tuple[str, datetime | None] | None:
    data = pickle_load(path)
    if not data:
        return None
    checked, state, at = data
    if 0 <= time.time() - checked < CACHE_TTL:
        return state, at
    return None


async def wait_between_accounts(seconds: int) -> None:
    label = f"Waiting {format_duration(seconds)}"
    if not sys.stdin.isatty():
        print(label, flush=True)
        await asyncio.sleep(seconds)
        return

    print(f"{label} · Enter to skip", end="", flush=True)
    loop = asyncio.get_running_loop()
    if sys.platform == "win32":
        msvcrt = cast(Any, importlib.import_module("msvcrt"))

        deadline = loop.time() + seconds
        while loop.time() < deadline:
            if msvcrt.kbhit() and msvcrt.getwch() == "\r":
                break
            await asyncio.sleep(0.1)
        print()
        return

    ready = asyncio.Event()
    fd = sys.stdin.fileno()
    loop.add_reader(fd, ready.set)
    try:
        await asyncio.wait_for(ready.wait(), seconds)
        os.read(fd, 4096)
    except TimeoutError:
        termios = cast(Any, importlib.import_module("termios"))

        termios.tcflush(fd, termios.TCIFLUSH)
        print()
    finally:
        loop.remove_reader(fd)


async def run(
    cfg: OmniConfig,
    command: str,
    names: list[str] | None,
    delay: int | None = None,
    force: bool = False,
) -> None:
    if key := cfg.captcha_key.get_secret_value():
        os.environ["CAPTCHA_KEY"] = key

    accounts = {x.name: x for x in cfg.accounts}
    if names is None:
        names = [x.name for x in cfg.accounts if command == "check" or x.enabled]
    if not names:
        raise AppError("No accounts selected")

    for name in names:
        if name not in accounts:
            raise AppError(f"Account not found: {name}")
        if command == "sign" and not accounts[name].enabled:
            raise AppError(f"Account is disabled: {name}")

    wallets: dict[str, str] = {}
    duplicates = 0
    for name in dict.fromkeys(names):
        address = parse_eth_key(accounts[name].privkey.get_secret_value(), name).address
        if address in wallets:
            print(f"Skipping {name}: same wallet as {wallets[address]}")
            duplicates += 1
            continue
        wallets[address] = name

    table = AutoTable(
        *(
            Column(label, justify="left")
            for label in ("Account", "Wallet", "VAR terms", "Signed at")
        )
    )
    counts: Counter[str] = Counter()
    action = sign_terms if command == "sign" else check_terms
    queried = False
    try:
        for i, (address, name) in enumerate(wallets.items(), 1):
            path = f".cache/omni_{address}_var_terms.pkl"
            cached = None if force else cached_status(path)
            label = f"[{i}/{len(wallets)}] {name}  {short_addr(address)}"
            if cached and (command == "check" or cached[1]):
                state, at = cached
                if command == "sign":
                    state = "already signed"
                print(f"{label}  {state} (cached)")
            else:
                if queried:
                    wait = cfg.balance_transfer_delay.sample() if delay is None else delay
                    await wait_between_accounts(wait)

                queried = True
                acc = OmniClient.from_config(accounts[name])
                if command == "sign":
                    print(f"[{i}/{len(wallets)}] {name}  {address}")
                try:
                    state, at = await action(acc)
                except (AppError, ApiError) as e:
                    print(f"{label}  error · {e}", file=sys.stderr)
                    state, at = "error", None
                except (errors.RequestsError, ValidationError, TimeoutError) as e:
                    print(f"{label}  error · {type(e).__name__}", file=sys.stderr)
                    state, at = "error", None
                else:
                    status = {"already signed": "signed", "declined": "not signed"}.get(
                        state, state
                    )
                    pickle_dump(path, (time.time(), status, at))
                    if command == "check":
                        print(f"{label}  {state}", flush=True)
                finally:
                    await acc.http.close()

            counts[state] += 1
            when = f"{at.astimezone():%Y-%m-%d %H:%M}" if at else None
            table.add_row(name, short_addr(address), state, when)
    finally:
        if counts:
            table.print()
            totals = ", ".join(f"{state}: {n}" for state, n in counts.items())
            print(f"Wallets: {counts.total()}/{len(wallets)} | {totals} | duplicates: {duplicates}")

    if counts["error"]:
        raise AppError(f"Failed accounts: {counts['error']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=["check", "sign"])
    parser.add_argument("names", metavar="NAME", nargs="*")
    parser.add_argument("--all", action="store_true", help="visit all accounts in order")
    parser.add_argument(
        "--delay", type=int, metavar="SECONDS", help="override balance_transfer_delay"
    )
    parser.add_argument("-f", "--force", action="store_true", help="refresh cached statuses")
    parser.add_argument("-c", "--config", default="configs/omni.toml")
    args = parser.parse_intermixed_args()
    if args.all == bool(args.names):
        parser.error("specify account names or --all")
    if args.delay is not None and args.delay < 1:
        parser.error("--delay must be at least one second")
    if args.command == "sign" and not sys.stdin.isatty():
        parser.error("Signing requires an interactive terminal")

    try:
        asyncio.run(
            run(
                OmniConfig.load(args.config),
                args.command,
                args.names or None,
                args.delay,
                args.force,
            )
        )
    except AppError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
