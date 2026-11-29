import hashlib
import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from curl_cffi.requests import errors
from eth_account import Account
from eth_account.messages import encode_typed_data

from lib import stark_crypto
from lib.http import ApiError

spec = importlib.util.spec_from_file_location(
    "extended_claim", Path(__file__).parents[1] / "scripts" / "extended-claim.py"
)
assert spec is not None and spec.loader is not None
claim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(claim)

KEY1 = "0x" + "11" * 32
KEY2 = "0x" + "22" * 32
ADDR1 = Account.from_key(KEY1).address
ADDR2 = Account.from_key(KEY2).address
STATEMENT = """# **XTEN Community Distribution Terms**

## **TL;DR**

- **Nothing to pay.** You pay nothing.

- **Accept by the deadline.** Accept by **31 December 2026**.

## **1. About these Terms**

- not a summary line

## **Schedule: Excluded Jurisdictions**

- North Korea

- United States
"""


def terms(statement: str = STATEMENT, **changes) -> dict:
    typed = {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}],
            "AirdropTermsAcceptance": [
                {"name": "statement", "type": "string"},
                {"name": "sha256", "type": "string"},
            ],
        },
        "primaryType": "AirdropTermsAcceptance",
        "domain": {"name": "extended.exchange"},
        "message": {
            "statement": "I agree to be bound by the XTEN Community Distribution Terms.",
            "sha256": hashlib.sha256(STATEMENT.encode()).hexdigest(),
        },
    }
    typed.update(changes)
    return {"statement": statement, "typedData": typed}


def wallet(**fields) -> object:
    w = claim.Wallet(name="w", account=Account.from_key(KEY1), proxy=None, l2_key="0x1")
    for k, v in fields.items():
        setattr(w, k, v)
    return w


def test_verify_terms_returns_the_signed_hash():
    assert claim.verify_terms(terms()) == hashlib.sha256(STATEMENT.encode()).hexdigest()


@pytest.mark.parametrize(
    "data",
    [
        terms(statement=STATEMENT + "\nchanged"),
        terms(primaryType="SpotTermsAcceptance"),
        terms(domain={"name": "extended.exchange", "chainId": 1}),
        terms(message={"statement": "XTEN Community Distribution Terms", "sha256": "0", "to": "x"}),
        terms(
            types={
                "EIP712Domain": [{"name": "name", "type": "string"}],
                "AirdropTermsAcceptance": [{"name": "statement", "type": "string"}],
            }
        ),
    ],
)
def test_verify_terms_refuses_an_unexpected_message(data):
    with pytest.raises(ValueError, match="nothing signed"):
        claim.verify_terms(data)


def test_sign_terms_recovers_to_the_wallet():
    data = terms()
    account = Account.from_key(KEY1)
    signature = claim.sign_terms(account, data["typedData"])
    message = encode_typed_data(full_message=data["typedData"])
    assert signature.startswith("0x") and len(signature) == 132
    assert Account.recover_message(message, signature=signature) == ADDR1


def test_terms_section_reads_bullets_of_one_section():
    assert claim.terms_section(STATEMENT, "TL;DR") == [
        "Nothing to pay. You pay nothing.",
        "Accept by the deadline. Accept by 31 December 2026.",
    ]
    excluded = claim.terms_section(STATEMENT, "Schedule: Excluded Jurisdictions")
    assert excluded == ["North Korea", "United States"]
    assert claim.terms_section(STATEMENT, "Missing") == []


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({}, claim.NO_ACCOUNT),
        ({"exists": True}, claim.NOT_ELIGIBLE),
        ({"exists": True, "points": Decimal(5)}, claim.TERMS_REQUIRED),
        ({"exists": True, "points": Decimal(5), "terms_signed": True}, claim.ALLOCATION_REQUIRED),
        (
            {"exists": True, "points": Decimal(5), "terms_signed": True, "recipient": ADDR2},
            claim.RECIPIENT_PENDING,
        ),
        (
            {
                "exists": True,
                "points": Decimal(5),
                "terms_signed": True,
                "recipient": ADDR1,
                "recipient_signed": True,
            },
            claim.REGISTERED,
        ),
        # A wallet without points that another wallet chose as its recipient.
        ({"exists": True, "has_airdrop": True}, claim.TERMS_REQUIRED),
        (
            {"exists": True, "has_airdrop": True, "terms_signed": True, "recipient_signed": True},
            claim.REGISTERED,
        ),
    ],
)
def test_status_follows_the_web_app(fields, status):
    assert wallet(**fields).status == status


def test_only_terms_and_allocation_steps_need_action():
    assert claim.needs_action(wallet(exists=True, points=Decimal(1)))
    assert claim.needs_action(wallet(exists=True, points=Decimal(1), terms_signed=True))
    assert not claim.needs_action(wallet(exists=True, points=Decimal(1), error="timeout"))
    assert not claim.needs_action(wallet(exists=True))


STARK_KEY = 0x3C1E9550E66958296D11B60F8E8E7A7AD990D07FA65D5F7652C4A6C87D4E3CC


class FakeApi:
    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self.account_id = None
        self.stark_key = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def login(self, l2_key):
        self.calls.append(("LOGIN", l2_key))
        self.stark_key = STARK_KEY

    async def api(self, method, path, *, params=None, json=None):
        self.calls.append((method, path))
        response = self.responses[(method, path)]
        if isinstance(response, Exception):
            raise response
        return response


def fake_api(monkeypatch, responses: dict) -> FakeApi:
    api = FakeApi(responses)
    monkeypatch.setattr(claim, "Extended", lambda *_args: api)
    return api


async def test_register_refuses_terms_that_changed_after_the_confirmation(monkeypatch):
    api = fake_api(
        monkeypatch,
        {
            ("POST", "/api/v1/user/wallet/validation"): {"id": "job"},
            ("GET", "/api/v1/user/wallet/validation/job"): {"result": "SUCCESS"},
            ("GET", "/api/v1/compliance/terms"): terms(),
        },
    )
    with pytest.raises(ValueError, match="changed"):
        await claim.register(wallet(exists=True, points=Decimal(1)), "0" * 64)
    assert ("POST", "/api/v1/compliance/terms") not in api.calls


async def test_register_signs_nothing_for_a_rejected_wallet(monkeypatch):
    api = fake_api(
        monkeypatch,
        {
            ("POST", "/api/v1/user/wallet/validation"): {"id": "job"},
            ("GET", "/api/v1/user/wallet/validation/job"): {"result": "REJECTED"},
        },
    )
    digest = claim.verify_terms(terms())
    with pytest.raises(ValueError, match="rejected"):
        await claim.register(wallet(exists=True, points=Decimal(1)), digest)
    assert api.calls[-1] == ("GET", "/api/v1/user/wallet/validation/job")


async def test_register_keeps_a_recipient_the_server_already_has(monkeypatch):
    api = fake_api(
        monkeypatch,
        {
            ("POST", "/api/v1/user/wallet/validation"): {"id": "job"},
            ("GET", "/api/v1/user/wallet/validation/job"): {"result": "SUCCESS"},
            ("GET", "/api/v1/compliance/terms"): terms(),
            ("POST", "/api/v1/compliance/terms"): {"termsSigned": True},
            ("GET", "/api/v1/user/airdrop"): {
                "wallet": {"walletType": "EVM", "address": ADDR2.lower()},
                "signed": True,
                "hasAirdrop": True,
            },
        },
    )
    w = wallet(exists=True, points=Decimal(1))
    await claim.register(w, claim.verify_terms(terms()))
    assert ("POST", "/api/v1/user/airdrop/allocation") not in api.calls
    assert w.recipient == ADDR2 and w.status == claim.REGISTERED


def write_config(path: Path, *rows: tuple[str, str]) -> str:
    body = "".join(f'[[accounts]]\nname = "{n}"\nprivkey = "{k}"\n\n' for n, k in rows)
    path.write_text(body)
    return str(path)


def test_select_wallets_dedups_evm_wallets_and_skips_other_keys(tmp_path):
    a = write_config(tmp_path / "a.toml", ("one", KEY1), ("sol", "4vJ9JU1bJJE96FWS"))
    b = write_config(tmp_path / "b.toml", ("again", KEY1), ("two", KEY2))
    wallets = claim.select_wallets([a, b], [])
    assert [(w.name, w.address) for w in wallets] == [("one", ADDR1), ("two", ADDR2)]


def test_select_wallets_by_name_and_address(tmp_path):
    a = write_config(tmp_path / "a.toml", ("one", KEY1), ("two", KEY2))
    assert [w.name for w in claim.select_wallets([a], ["two"])] == ["two"]
    assert [w.name for w in claim.select_wallets([a], [ADDR1.lower()])] == ["one"]
    with pytest.raises(ValueError, match="No account named 'three'"):
        claim.select_wallets([a], ["three"])


def test_select_wallets_refuses_a_name_with_two_keys(tmp_path):
    a = write_config(tmp_path / "a.toml", ("one", KEY1))
    b = write_config(tmp_path / "b.toml", ("one", KEY2))
    with pytest.raises(ValueError, match="use -c"):
        claim.select_wallets([a, b], ["one"])


def test_login_payload_matches_the_web_app():
    account = Account.from_key(KEY1)
    stark_key = claim.stark_private_key(account)
    now = datetime(2026, 11, 29, 19, 40, 53, 97000, tzinfo=UTC)
    body = claim.login_payload(account, stark_key, now)
    creation = body["accountCreation"]
    assert creation == {
        "host": "extended.exchange",
        "accountIndex": 0,
        "wallet": ADDR1,
        "tosAccepted": True,
        "action": "REGISTER",
        "time": "2026-11-29T19:40:53.097Z",
    }
    message = claim.typed_message("AccountRegistration", claim.REGISTRATION_FIELDS, creation)
    assert Account.recover_message(message, signature=body["l1Signature"]) == ADDR1
    public = int(body["l2Key"], 16)
    assert public == stark_crypto.public_key(stark_key)
    r, s = (int(body["l2Signature"][k], 16) for k in ("r", "s"))
    msg_hash = stark_crypto.pedersen_hash(int(ADDR1, 16), public)
    assert stark_crypto.verify(msg_hash, r, s, stark_crypto.public_point(stark_key))


async def test_login_sends_nothing_when_the_derived_key_is_not_the_accounts(monkeypatch):
    api = claim.Extended(Account.from_key(KEY1), None)

    async def no_request(*_args, **_kwargs):
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(api, "request", no_request)
    with pytest.raises(ValueError, match="differs"):
        await api.login("0x1")
    await api.close()


META = claim.WithdrawMeta(
    domain=stark_crypto.StarknetDomain("Perpetuals", "v0", "SN_MAIN", 1),
    collateral_id="0x" + "ab" * 20,
    precision=6,
    resolution=10**6,
    chains=["ARC", "ETH", "ARB"],
)
BRIDGE = "0x" + "07" * 32


def funded(**fields) -> object:
    base = {"exists": True, "account_id": 7, "vault": 207, "bridge": BRIDGE}
    return wallet(**base, **fields)


def test_read_withdraw_meta_takes_xten_and_its_routes():
    starknet = {"name": "Perpetuals", "version": "v0", "chainId": "SN_MAIN", "revision": 1}
    assets = [
        {"name": "USD", "starkexId": "0x1", "precision": 6, "starkexResolution": 1000000},
        {"name": "XTENSPOT", "starkexId": "0xab", "precision": 6, "starkexResolution": 1000000},
    ]
    cctp = {"assets": [{"symbol": "XTENSPOT", "withdrawalRoutes": {"chains": ["ARC", "ARB"]}}]}
    meta = claim.read_withdraw_meta(starknet, assets, cctp)
    assert meta.collateral_id == "0xab" and meta.resolution == 10**6
    assert meta.chains == ["ARC", "ARB"] and meta.domain.chain_id == "SN_MAIN"
    with pytest.raises(ValueError, match="no XTENSPOT"):
        claim.read_withdraw_meta(starknet, assets[:1], cctp)


def test_withdrawal_expiration_follows_the_web_app():
    # ceil(ms(now + 15 days) / 1000) + 14 days
    now = datetime(2026, 11, 29, 21, 14, 10, 400000, tzinfo=UTC)
    expected = int((now + timedelta(days=15)).timestamp()) + 1 + 14 * 24 * 3600
    assert claim.withdrawal_expiration(now) == expected
    assert claim.withdrawal_expiration(now.replace(microsecond=0)) == expected - 1


def test_withdrawal_payload_signs_the_settlement():
    now = datetime(2026, 11, 29, 21, 14, 10, tzinfo=UTC)
    w = funded()
    body = claim.withdrawal_payload(w, STARK_KEY, META, Decimal("902.130"), "ARB", now=now, salt=5)
    settlement = body["settlement"]
    assert body["accountId"] == "7" and body["amount"] == "902.13" and body["chainId"] == "ARB"
    assert body["asset"] == "XTENSPOT" and "quoteId" not in body
    assert settlement["recipient"] == BRIDGE and settlement["positionId"] == 207
    assert settlement["amount"] == "902130000" and settlement["salt"] == 5
    args = stark_crypto.withdrawal_hash(
        int(BRIDGE, 16),
        207,
        int(META.collateral_id, 16),
        902130000,
        settlement["expiration"]["seconds"],
        5,
    )
    public = stark_crypto.public_key(STARK_KEY)
    msg = stark_crypto.message_hash(META.domain, public, args)
    r, s = (int(settlement["signature"][k], 16) for k in ("r", "s"))
    assert not settlement["signature"]["r"].startswith("0x")
    assert stark_crypto.verify(msg, r, s, stark_crypto.public_point(STARK_KEY))


def test_withdrawal_payload_refuses_an_amount_below_the_resolution():
    now = datetime(2026, 11, 29, tzinfo=UTC)
    with pytest.raises(ValueError, match="resolution"):
        claim.withdrawal_payload(
            funded(), STARK_KEY, META, Decimal("1.0000001"), "ARB", now=now, salt=1
        )


def test_withdraw_amount_rounds_down_to_the_asset_precision():
    assert claim.withdraw_amount(funded(xten=Decimal("902.1398559")), META) == Decimal("902.139855")


def balances(xten: str) -> list[dict]:
    return [{"asset": "XTENSPOT", "availableToWithdraw": xten}]


def funds_api(monkeypatch, xten: str, pending: list, post=None) -> FakeApi:
    responses = {
        ("GET", "/api/v1/user/spot/balances"): balances(xten),
        ("GET", "/api/v1/user/asset-operations"): pending,
    }
    if post is not None:
        responses[("POST", "/api/v1/user/withdrawal")] = post
    return fake_api(monkeypatch, responses)


async def test_send_withdrawal_sends_once_after_a_fresh_read(monkeypatch):
    api = funds_api(monkeypatch, "10.5", [], post=123)
    await claim.send_withdrawal(funded(xten=Decimal("10.5")), META, "ARB", Decimal("10.5"))
    assert api.calls.count(("POST", "/api/v1/user/withdrawal")) == 1
    assert api.account_id == 7


async def test_send_withdrawal_skips_a_wallet_with_a_withdrawal_in_progress(monkeypatch):
    api = funds_api(monkeypatch, "10.5", [{"id": "1", "status": "IN_PROGRESS"}])
    with pytest.raises(ValueError, match="in progress"):
        await claim.send_withdrawal(funded(xten=Decimal("10.5")), META, "ARB", Decimal("10.5"))
    assert ("POST", "/api/v1/user/withdrawal") not in api.calls


async def test_send_withdrawal_refuses_a_balance_that_fell(monkeypatch):
    api = funds_api(monkeypatch, "3", [])
    with pytest.raises(ValueError, match="fell"):
        await claim.send_withdrawal(funded(xten=Decimal("10.5")), META, "ARB", Decimal("10.5"))
    assert ("POST", "/api/v1/user/withdrawal") not in api.calls


async def test_send_withdrawal_does_not_retry_a_lost_response(monkeypatch):
    api = funds_api(monkeypatch, "10.5", [], post=errors.RequestsError("timeout"))
    with pytest.raises(ValueError, match="may have arrived"):
        await claim.send_withdrawal(funded(xten=Decimal("10.5")), META, "ARB", Decimal("10.5"))
    assert api.calls.count(("POST", "/api/v1/user/withdrawal")) == 1


async def test_read_funds_takes_404_as_no_balance(monkeypatch):
    class Rep:
        status_code = 404
        text = ""

    api = fake_api(
        monkeypatch,
        {
            ("GET", "/api/v1/user/spot/balances"): ApiError("GET", Rep()),  # type: ignore[arg-type]
            ("GET", "/api/v1/user/asset-operations"): [],
        },
    )
    w = funded(xten=Decimal(5))
    await claim.read_funds(api, w)
    assert w.xten == 0 and w.withdrawals == 0


def meta_api(monkeypatch, chains: list[str]) -> FakeApi:
    starknet = {"name": "Perpetuals", "version": "v0", "chainId": "SN_MAIN", "revision": 1}
    asset = {"name": "XTENSPOT", "starkexId": "0xab", "precision": 6, "starkexResolution": 10**6}
    cctp = {"assets": [{"symbol": "XTENSPOT", "withdrawalRoutes": {"chains": chains}}]}
    return fake_api(
        monkeypatch,
        {
            ("GET", "/api/v1/info/starknet"): starknet,
            ("GET", "/api/v1/info/assets"): [asset],
            ("GET", "/api/v1/info/cctp"): cctp,
        },
    )


async def test_withdraw_refuses_a_chain_without_a_route(monkeypatch):
    api = meta_api(monkeypatch, ["ARC", "ETH"])
    monkeypatch.setattr(claim, "confirm", lambda _q: pytest.fail("asked to confirm"))
    with pytest.raises(ValueError, match="cannot be withdrawn to ARB"):
        await claim.withdraw([funded(xten=Decimal(1))], "ARB")
    assert ("POST", "/api/v1/user/withdrawal") not in api.calls


async def test_withdraw_sends_nothing_without_confirmation(monkeypatch):
    api = meta_api(monkeypatch, ["ARB"])
    monkeypatch.setattr(claim, "confirm", lambda _q: False)
    busy = funded(xten=Decimal(1), withdrawals=1)
    assert await claim.withdraw([funded(xten=Decimal(1)), busy], "ARB") == 1
    assert ("POST", "/api/v1/user/withdrawal") not in api.calls


CCTP = {
    "assets": [
        {
            "symbol": "XTENSPOT",
            "decimals": 6,
            "depositRoutes": [
                {"chain": "ETH", "tokenAddress": "0x" + "ab" * 20},
                {"chain": "ARB", "tokenAddress": "0x" + "cd" * 20},
            ],
            "withdrawalRoutes": {"chains": ["ARC", "ETH", "ARB"]},
        }
    ]
}


def test_xten_token_is_the_one_extended_lists_on_the_chain():
    token = claim.xten_token(CCTP, "ARB")
    assert token.address.lower() == "0x" + "cd" * 20 and token.decimals == 6
    with pytest.raises(ValueError, match="no XTEN token on ARC"):
        claim.xten_token(CCTP, "ARC")


async def test_swap_refuses_a_chain_without_usdc_before_any_request(monkeypatch):
    monkeypatch.setattr(claim, "Extended", lambda *_args: pytest.fail("no request expected"))
    with pytest.raises(ValueError, match="No swap to USDC on ARC"):
        await claim.swap([funded()], "ARC")


async def test_swap_wallet_without_xten_asks_nothing(monkeypatch):
    class Rpc:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

    async def chain_ok(*_args):
        pass

    async def no_balance(*_args):
        return 0

    async def no_swap(*_args, **_kwargs):
        pytest.fail("no swap expected")

    monkeypatch.setattr(claim.evm, "create_rpc", lambda *_args: Rpc())
    monkeypatch.setattr(claim.evm, "check_chain", chain_ok)
    monkeypatch.setattr(claim.evm, "get_token_bal", no_balance)
    monkeypatch.setattr(claim.evm, "relay_swap", no_swap)
    network = claim.evm.ARBITRUM
    token = claim.xten_token(CCTP, "ARB")
    await claim.swap_wallet(funded(), network, token, network.stables["USDC"])
