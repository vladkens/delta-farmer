import json
from decimal import Decimal
from unittest.mock import AsyncMock

import base58
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature

from clients.lighter import _core_withdrawal_asset
from clients.pacifica import SOLANA, PacificaClient, SolanaToken
from clients.rise import RiseWithdrawalPermit, RiseWithdrawalRoute, _bridge_job_state
from lib.evm import ARBITRUM, EvmToken
from lib.http import ApiError
from strategy.withdrawal import WithdrawalInfo

# Synthetic keys, never used for an on-chain account or network authentication.
EVM_KEY = "0x" + "01" * 32
SOLANA_KEY = list(bytes(Keypair.from_seed(bytes(range(32)))))

RISE_USDC = EvmToken("USDC.e", "0xe436820ba0c69702c1d3e601d421c0ef38262739", 6)
ROUTE = RiseWithdrawalRoute(
    src_eid=30401,
    dst_eid=30110,
    router="0xE5E6268977575ccFcB50055c17a4563b8b0Ce24E",
    token=RISE_USDC,
    network=ARBITRUM,
    dst_token=ARBITRUM.stables["USDC"],
)
MANAGER = "0x2c03c7d7e2974c6599b6b108879109281ef3f818"
DOMAIN = {
    "name": "RISEx.CollateralManager",
    "version": "1",
    "chainId": 4153,
    "verifyingContract": MANAGER,
}


def test_core_withdraws_usdc_to_arbitrum_above_the_web_minimum():
    usdc = {"asset_id": 3, "symbol": "USDC", "l1_decimals": 6}
    asset = _core_withdrawal_asset({"asset_details": [usdc]})

    assert (asset.network, asset.token) == (ARBITRUM, ARBITRUM.stables["USDC"])
    assert (asset.asset_index, asset.min_amount) == (3, Decimal(4))
    with pytest.raises(ApiError, match="Unexpected Lighter Core withdrawal metadata"):
        _core_withdrawal_asset({"asset_details": [{**usdc, "asset_id": 2}]})


def test_rise_permit_signs_the_gross_amount_and_witnesses_the_net():
    owner = Account.from_key(EVM_KEY)
    permit = RiseWithdrawalPermit(
        route=ROUTE,
        verifier=MANAGER,
        owner=owner.address,
        receiver=owner.address,
        amount=10_000_000,
        fee=1_000_000,
        nonce=7,
        deadline=1_800_000_000,
    )
    data = permit.typed_data(DOMAIN)
    signed = owner.sign_message(encode_typed_data(full_message=data))
    signature = "0x" + signed.signature.hex()
    request = permit.request(signature, "withdraw-id")

    assert data["message"]["permitted"] == {"token": RISE_USDC.address, "amount": 10_000_000}
    assert data["message"]["spender"] == ROUTE.router
    assert data["message"]["witness"]["netAmount"] == 9_000_000
    assert data["message"]["witness"]["verifier"] == MANAGER
    assert Account.recover_message(encode_typed_data(full_message=data), signature=signature) == (
        owner.address
    )
    # r || s || v with v 27 or 28, the shape the web app normalizes signatures to.
    assert len(signature) == 132 and signature[-2:] in ("1b", "1c")
    assert request["amount"] == "10000000"
    assert (request["srcEid"], request["dstEid"], request["dappId"]) == (30401, 30110, 0)
    assert request["permit"] == {
        "type": 2,
        "target": MANAGER,
        "deadline": "1800000000",
        "nonce": "7",
        "signature": signature,
    }


@pytest.mark.parametrize(
    ("item", "state"),
    [
        ({"status": "completed", "lz_status": "DELIVERED"}, "delivered"),
        ({"status": "processing", "lz_status": "lz_delivered"}, "delivered"),
        ({"status": "failed", "lz_status": None}, "failed"),
        ({"status": "processing", "lz_status": "lz_blocked"}, "failed"),
        ({"status": "processing", "lz_status": "INFLIGHT"}, "pending"),
        ({"status": "queued"}, "pending"),
    ],
)
def test_rise_bridge_job_reads_like_the_web_history(item, state):
    assert _bridge_job_state(item) == state


@pytest.fixture
async def pacifica():
    client = PacificaClient("test", SOLANA_KEY)
    client.http.request = AsyncMock(side_effect=AssertionError("Unexpected network request"))
    try:
        yield client
    finally:
        await client.http.close()


def pacifica_info(balance: str, available: str, **fields) -> WithdrawalInfo:
    token = SolanaToken("USDC", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", 6)
    return WithdrawalInfo(
        "Pacifica",
        SOLANA,
        token,
        Decimal(balance),
        Decimal(available),
        fee=Decimal(1),
        fee_included=True,
        **fields,
    )


@pytest.mark.parametrize(
    ("amount", "info", "error"),
    [
        ("1", pacifica_info("50", "50"), "must exceed the 1 USDC fee"),
        ("40", pacifica_info("50", "30"), "exceeds safe USDC amount"),
        ("10", pacifica_info("50", "50", unavailable="open positions"), "blocked: open positions"),
    ],
    ids=["fee", "limit", "blocked"],
)
async def test_pacifica_refuses_before_signing(pacifica, monkeypatch, amount, info, error):
    monkeypatch.setattr(pacifica, "withdrawal_info", AsyncMock(return_value=info))
    pacifica._call = AsyncMock(side_effect=AssertionError("Unexpected API call"))

    with pytest.raises(ApiError, match=error):
        await pacifica.withdraw(Decimal(amount))


async def test_pacifica_withdrawal_is_signed_for_the_own_solana_account(pacifica, monkeypatch):
    monkeypatch.setattr(
        pacifica, "withdrawal_info", AsyncMock(return_value=pacifica_info("50", "50"))
    )
    monkeypatch.setattr(pacifica, "_wait_for_withdrawal", AsyncMock(return_value="tx"))
    result = {"batch_nonce": 42, "requested_amount": "50", "fee_amount": "1"}
    pacifica._call = AsyncMock(return_value={"success": True, "data": result})

    assert await pacifica.withdraw(Decimal("49.9999999")) == "tx"

    method, path = pacifica._call.await_args.args
    body = pacifica._call.await_args.kwargs["json"]
    assert (method, path) == ("POST", "/account/withdraw")
    assert pacifica._call.await_args.kwargs["retry"] is False
    assert body["account"] == pacifica.address
    assert body["amount"] == "49.999999"
    assert "destination_chain" not in body
    signed = {
        "type": "withdraw",
        "data": {"amount": "49.999999"},
        "timestamp": body["timestamp"],
        "expiry_window": body["expiry_window"],
    }
    message = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
    signature = Signature(base58.b58decode(body["signature"]))
    assert signature.verify(Pubkey.from_string(pacifica.address), message)
