import base64
import hashlib
import json
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import base58
import pytest
from cryptography.hazmat.primitives.asymmetric.ec import ECDSA
from cryptography.hazmat.primitives.hashes import SHA256
from eth_account import Account
from eth_account.messages import encode_typed_data
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature

from clients.lighter import _core_withdrawal_asset
from clients.n1 import (
    N1Client,
    N1Turnkey,
    UnifoldTerms,
    _fb,
    _fv,
    _intent_wallet,
    _parse_fields,
    _read_receipt,
    _session_proof,
    _transferable,
    _unifold_destination,
    _unifold_terms,
    _unifold_withdrawal,
    _vi,
    _withdraw_action,
)
from clients.pacifica import SOLANA, PacificaClient, SolanaToken
from clients.rise import RiseClient, RiseWithdrawalPermit, RiseWithdrawalRoute, _bridge_job_state
from lib.evm import ARBITRUM, EvmToken
from lib.http import ApiError
from lib.models import DurationSec, TimeRange
from strategy import withdrawal as withdrawal_strategy
from strategy.deposit import DepositConfig
from strategy.withdrawal import WithdrawalInfo, run_withdrawals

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


async def test_rise_wait_survives_a_failed_status_request(monkeypatch):
    monkeypatch.setattr("clients.rise.WITHDRAWAL_POLL_DELAY", 0)
    done = {"job_id": "j", "status": "completed", "lz_dst_tx_hash": "0xtx"}
    client = RiseClient("test", EVM_KEY)
    client._call = AsyncMock(side_effect=[ApiError("502"), {"items": [done]}])
    try:
        assert await client._wait_for_bridge_job("j") == "0xtx"
    finally:
        await client.http.close()


async def test_pacifica_wait_survives_a_failed_status_request(pacifica, monkeypatch):
    monkeypatch.setattr("clients.pacifica.WITHDRAWAL_POLL_DELAY", 0)
    done = {"batch_nonce": 7, "amount": "10", "transaction_id": "tx"}
    pacifica._call = AsyncMock(side_effect=[ApiError("502"), {"data": [done]}])
    assert await pacifica._wait_for_withdrawal(7) == "tx"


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


# MARK: N1

N1_USER = bytes(range(32))
N1_INTENT = bytes(range(32, 64))
N1_UNIFOLD_USDC = {
    "symbol": "USDC",
    "chains": [
        {"chain_type": "ethereum", "chain_id": "8453", "token_address": "0x8335", "decimals": 6},
        {
            "chain_type": "ethereum",
            "chain_id": "42161",
            "token_address": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
            "decimals": 6,
            "minimum_deposit_amount_usd": 3,
            "max_slippage_percent": 0.25,
        },
    ],
}


def test_n1_withdraw_action_follows_the_schema():
    action = _withdraw_action(1_800_000_000, 0, 34_340_300, N1_INTENT, N1_USER, "USDC", 6)

    # Action: current_timestamp=1, withdraw=10; no nonce, no session.
    fields = _parse_fields(action)
    assert fields.keys() == {1, 10}
    assert fields[1] == [1_800_000_000]
    # Withdraw: amount=3, dest_pubkey=4, user_pubkey=6, token_display=7; token_id 0 and
    # HEX framing are proto3 defaults and stay off the wire, like the web app's bytes.
    withdraw = _parse_fields(fields[10][0])
    assert withdraw == {3: [34_340_300], 4: [N1_INTENT], 6: [N1_USER], 7: [b"\n\x04USDC\x10\x06"]}
    assert _parse_fields(withdraw[7][0]) == {1: [b"USDC"], 2: [6]}
    assert _parse_fields(_withdraw_action(1, 2, 5, N1_INTENT, N1_USER, "USDC", 6)[4:])[1] == [2]


def test_n1_receipt_reads_the_withdraw_result():
    # Receipt: action_id=1, withdraw_result=39 {token_id, amount, balance, account_id, fee, ...}.
    result = _fv(2, 33_340_028) + _fv(3, 11_318) + _fv(4, 8989) + _fv(5, 1_000_272)
    payload = _fv(1, 77) + _fb(39, result + _fb(6, N1_INTENT))

    receipt = _read_receipt(_vi(len(payload)) + payload)

    assert receipt["action_id"] == 77
    assert receipt["withdraw"] == {
        "amount": 33_340_028,
        "balance": 11_318,
        "account_id": 8989,
        "fee": 1_000_272,
    }


@pytest.mark.parametrize(
    ("margins", "cash", "expected"),
    [
        ({"omf": 34.3516, "imf": 0, "cmf": 0, "pn": 0}, "34.351618", "34.3515"),
        ({"omf": 100, "imf": 20, "cmf": 10, "pn": 50}, "100", "79.9999"),
        ({"omf": 100, "imf": 0, "cmf": 50, "pn": 0}, "60", "9.949849"),
        ({"omf": 0.0001, "imf": 0, "cmf": 0, "pn": 0}, "0.0001", "0"),
        (None, "10", "0"),
    ],
    ids=["idle", "initial-margin", "cash", "dust", "no-margins"],
)
def test_n1_transferable_matches_the_web_formula(margins, cash, expected):
    assert _transferable(margins, Decimal(cash)) == Decimal(expected)


def test_n1_unifold_route_to_arbitrum_usdc():
    destinations = {"data": [N1_UNIFOLD_USDC]}
    deposits = {"data": [N1_UNIFOLD_USDC]}

    terms = _unifold_terms(destinations, deposits)

    assert terms == UnifoldTerms(Decimal(3), Decimal("0.25"))
    chains = [{**x, "minimum_deposit_amount_usd": 4} for x in N1_UNIFOLD_USDC["chains"]]
    assert _unifold_terms(destinations, {"data": [{"symbol": "USDC", "chains": chains}]}) == (
        UnifoldTerms(Decimal(4), Decimal("0.25"))
    )
    with pytest.raises(ApiError, match="no N1 route"):
        _unifold_terms({"data": [{**N1_UNIFOLD_USDC, "chains": chains[:1]}]}, deposits)


def test_n1_intent_wallet_must_pay_the_own_address():
    owner = Account.from_key(EVM_KEY).address
    wallet = {
        "id": "wallet_1",
        "address": base58.b58encode(N1_INTENT).decode(),
        "address_type": "n1",
        "chain_type": "solana",
        "action_type": "withdraw",
        **_unifold_destination(owner.lower()),
    }
    other = {**wallet, "id": "wallet_0", "address_type": "solana"}

    assert _intent_wallet({"data": [other, wallet]}, owner) == wallet
    with pytest.raises(ApiError, match="unexpected withdrawal wallet"):
        _intent_wallet({"data": [{**wallet, "recipient_address": "0x" + "00" * 20}]}, owner)
    with pytest.raises(ApiError, match="unexpected withdrawal wallet"):
        _intent_wallet({"data": [{**wallet, "destination_chain_id": "8453"}]}, owner)

    body = _unifold_withdrawal("req", 8989, "sender", wallet, owner, 34_340_300)
    assert body == {
        "requestId": "req",
        "sourceAccountId": 8989,
        "sourceWalletAddress": "sender",
        "depositWalletId": "wallet_1",
        "withdrawalIntentAddress": wallet["address"],
        "finalRecipientAddress": owner,
        "destinationChainType": "ethereum",
        "destinationChainId": "42161",
        "destinationTokenAddress": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
        "destinationTokenSymbol": "USDC",
        "grossAmountBaseUnit": "34340300",
    }


def test_n1_session_proof_signs_the_canonical_request():
    message = _session_proof("get", "/v1/app/x?b=2&a=1", "", "1800000000000", "nonce")

    assert message.split("\n") == [
        "N1-SESSION-STAMP-V1",
        "GET",
        "/v1/app/x?a=1&b=2",
        hashlib.sha256(b"").hexdigest(),
        "1800000000000",
        "nonce",
    ]
    body = _session_proof("POST", "/v1/app/x", '{"a":1}', "1", "n").split("\n")[3]
    assert body == hashlib.sha256(b'{"a":1}').hexdigest()


def test_n1_session_headers_carry_a_verifiable_stamp():
    turnkey = N1Turnkey(EVM_KEY)
    turnkey._session_token = "session-token"

    headers = turnkey.session_headers("POST", "/v1/app/x", "{}")

    assert headers["Authorization"] == "Bearer session-token"
    stamp = headers["X-N1-Session-Stamp"]
    stamp = json.loads(base64.urlsafe_b64decode(stamp + "=" * (-len(stamp) % 4)))
    assert stamp["scheme"] == "SIGNATURE_SCHEME_TK_API_P256"
    assert stamp["publicKey"] == turnkey._ephem_pubkey_hex
    message = _session_proof(
        "POST",
        "/v1/app/x",
        "{}",
        headers["X-N1-Session-Timestamp"],
        headers["X-N1-Session-Nonce"],
    )
    key = turnkey._ephem_key.public_key()
    key.verify(bytes.fromhex(stamp["signature"]), message.encode(), ECDSA(SHA256()))


def n1_info(balance: str, available: str, **fields) -> WithdrawalInfo:
    return WithdrawalInfo(
        "N1",
        ARBITRUM,
        ARBITRUM.stables["USDC"],
        Decimal(balance),
        Decimal(available),
        fee=Decimal("1.01"),
        fee_included=True,
        min_amount=Decimal(5),
        **fields,
    )


@pytest.mark.parametrize(
    ("quantity", "info", "sent", "status"),
    [
        (None, n1_info("34.351618", "34.3515"), ["34.3515"], "withdraw"),
        (Decimal(10), n1_info("34.351618", "34.3515"), ["10"], "withdraw"),
        (Decimal(4), n1_info("34.351618", "34.3515"), [], "safe amount <$5.00"),
        (None, n1_info("4.9", "4.8999"), [], "safe amount <$5.00"),
        (None, n1_info("50", "50", unavailable="open positions"), [], "open positions"),
    ],
    ids=["full", "quantity", "below-minimum", "small-balance", "blocked"],
)
async def test_n1_plan_takes_the_fee_from_the_amount(
    monkeypatch, capsys, quantity, info, sent, status
):
    class N1Account:
        name = "acc"
        withdrawn: list[Decimal] = []

        async def withdrawal_info(self) -> WithdrawalInfo:
            return info

        async def withdraw(self, amount: Decimal) -> str:
            self.withdrawn.append(amount)
            return "id"

    account = N1Account()
    account.withdrawn = []
    monkeypatch.setattr(withdrawal_strategy, "confirm", Mock(return_value=True))
    monkeypatch.setattr(withdrawal_strategy.asyncio, "sleep", AsyncMock())
    cfg = DepositConfig.model_construct(
        balance_target=None,
        balance_target_jitter_pct=Decimal(0),
        deposit_min_amount=Decimal(0),
        balance_transfer_delay=TimeRange(min=DurationSec(30), max=DurationSec(30)),
    )

    await run_withdrawals([account], cfg, withdraw_full=True, quantity=quantity)

    out = capsys.readouterr().out
    assert account.withdrawn == [Decimal(x) for x in sent]
    assert status in out
    assert "fee: $1.01 from amount" in out


@pytest.mark.parametrize(
    ("amount", "info", "error"),
    [
        ("4.99", n1_info("50", "50"), "at least 5 USDC"),
        ("40", n1_info("50", "30"), "exceeds safe USDC amount"),
        ("10", n1_info("50", "50", unavailable="open orders"), "blocked: open orders"),
    ],
    ids=["minimum", "limit", "blocked"],
)
async def test_n1_refuses_before_sending(monkeypatch, amount, info, error):
    client = N1Client("test", EVM_KEY)
    monkeypatch.setattr(client, "withdrawal_info", AsyncMock(return_value=info))
    for name in ("_app", "_unifold", "_submit_raw", "_call"):
        monkeypatch.setattr(client, name, AsyncMock(side_effect=AssertionError(name)))
    monkeypatch.setattr(client._turnkey, "sign_payload", AsyncMock(side_effect=AssertionError))

    with pytest.raises(ApiError, match=error):
        await client.withdraw(Decimal(amount))
