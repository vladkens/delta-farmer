# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | The front door is locked, the bridge is not
"""Withdraw USDC from Hyperliquid to Arbitrum through the API, without the web app.

Useful when the web app refuses a wallet its screening flagged as high risk.

    uv run scripts/hl-withdraw.py main                      # dry run: balance and plan
    uv run scripts/hl-withdraw.py main --amount 10 --send   # a small test first
    uv run scripts/hl-withdraw.py main --send               # all that is withdrawable
    uv run scripts/hl-withdraw.py 0xADDRESS --to 0xOTHER --send

The key and proxy come from configs/*.toml, by account name or address. Hyperliquid takes
a 1 USDC fee from the amount; the rest arrives on Arbitrum in minutes. --send asks before sending.
"""

import argparse
import time
import tomllib
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

from curl_cffi import requests
from eth_account.messages import encode_typed_data
from eth_utils import is_address, to_checksum_address

from lib.errors import AppError
from lib.http import parse_proxy
from lib.models import AccountConfig
from lib.utils import confirm, parse_eth_key

API = "https://api.hyperliquid.xyz"
CHAIN_ID = 0x66EEE  # signatureChainId the official SDK uses
CONFIGS = Path(__file__).resolve().parents[1] / "configs"

# https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/exchange-endpoint#initiate-a-withdrawal-request
TYPES = {
    "EIP712Domain": [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
        {"name": "verifyingContract", "type": "address"},
    ],
    "HyperliquidTransaction:Withdraw": [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"},
    ],
}
DOMAIN = {
    "name": "HyperliquidSignTransaction",
    "version": "1",
    "chainId": CHAIN_ID,
    "verifyingContract": "0x0000000000000000000000000000000000000000",
}


def post(path: str, pld: dict, proxy: str | None) -> Any:
    rep = requests.post(f"{API}/{path}", json=pld, proxy=parse_proxy(proxy), timeout=20)
    if not rep.ok:
        raise SystemExit(f"Hyperliquid {path}: {rep.status_code} {rep.text}")
    return rep.json()


def find_account(who: str, configs: Path = CONFIGS) -> AccountConfig:
    found: dict[str, AccountConfig] = {}
    for path in sorted(configs.glob("*.toml")):
        for x in tomllib.loads(path.read_text(encoding="utf-8")).get("accounts", []):
            if x.get("type", "evm") != "evm" or not str(x.get("privkey", "")).strip():
                continue
            if not who.startswith("0x") and x["name"] != who:
                continue  # other keys stay encrypted

            cfg = AccountConfig.model_validate(x)
            try:
                addr = parse_eth_key(cfg.privkey.get_secret_value(), cfg.name).address
            except AppError:
                continue  # a Solana key, as in configs/pacifica.toml
            if cfg.name == who or addr.lower() == who.lower():
                found.setdefault(addr, cfg)

    if not found:
        raise SystemExit(f"No EVM key for {who} in {configs}/*.toml")
    if len(found) > 1:
        raise SystemExit(
            f"{who} has different keys in several configs, use one of: {', '.join(found)}"
        )
    return next(iter(found.values()))


def available(addr: str, proxy: str | None) -> Decimal:
    mode = post("info", {"type": "userAbstraction", "user": addr}, proxy)
    if mode in ("unifiedAccount", "portfolioMargin"):
        rs = post("info", {"type": "spotClearinghouseState", "user": addr}, proxy)
        rs = rs["tokenToAvailableAfterMaintenance"]
        return next((Decimal(v) for t, v in rs if t == 0), Decimal(0))

    rs = post("info", {"type": "clearinghouseState", "user": addr}, proxy)
    return Decimal(rs["withdrawable"])


def plan_amount(amount: Decimal | None, free: Decimal) -> Decimal:
    rs = (free if amount is None else amount).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if rs <= 1 or rs > free:
        raise SystemExit(
            f"Cannot withdraw {rs} USDC: it must be over 1 and within {free:f} available"
        )
    return rs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("account", help="account name or address from configs/*.toml")
    ap.add_argument("--to", help="destination on Arbitrum, default: the same address")
    ap.add_argument("--amount", type=Decimal, help="USDC, default: all that is withdrawable")
    ap.add_argument("--send", action="store_true", help="sign and send, otherwise a dry run")
    args = ap.parse_args()
    if args.to and not is_address(args.to):
        ap.error(f"--to is not a valid address: {args.to}")

    cfg = find_account(args.account)
    acc = parse_eth_key(cfg.privkey.get_secret_value(), cfg.name)
    dest = to_checksum_address(args.to or acc.address).lower()
    free = available(acc.address, cfg.proxy)
    amount = plan_amount(args.amount, free)
    print(f"account   {cfg.name} {acc.address}")
    print(f"available {free:f} USDC")
    print(f"withdraw  {amount} USDC -> {dest} on Arbitrum, {amount - 1} after the 1 USDC fee")
    if not args.send:
        print("Dry run: add --send to sign and send")
        return
    if not confirm(f"Send {amount} USDC to {dest}?"):
        return

    nonce = int(time.time() * 1000)
    action = {
        "type": "withdraw3",
        "hyperliquidChain": "Mainnet",
        "signatureChainId": hex(CHAIN_ID),
        "destination": dest,
        "amount": str(amount),
        "time": nonce,
    }
    msg = {k: action[k] for k in ("hyperliquidChain", "destination", "amount", "time")}
    pld = {
        "types": TYPES,
        "domain": DOMAIN,
        "primaryType": "HyperliquidTransaction:Withdraw",
        "message": msg,
    }
    sig = acc.sign_message(encode_typed_data(full_message=pld))
    sig = {"r": f"0x{sig.r:064x}", "s": f"0x{sig.s:064x}", "v": sig.v}
    rep = post("exchange", {"action": action, "nonce": nonce, "signature": sig}, cfg.proxy)
    if rep.get("status") != "ok":
        raise SystemExit(f"Hyperliquid refused the withdrawal: {rep}")
    print("Sent: USDC should arrive on Arbitrum in a few minutes")


if __name__ == "__main__":
    main()
