import asyncio

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from apps import omni as app
from clients.omni import OmniClient, OmniTermsStatus, parse_terms_acknowledgement
from lib.errors import AppError
from lib.http import ApiError

KEY = "0x" + "11" * 32
SIGNED = OmniTermsStatus.model_validate({"required": True, "signed_at": "2026-12-25T00:00:00Z"})
UNSIGNED = OmniTermsStatus(required=True, signed_at=None)


def make_client(monkeypatch, message: str | None = None):
    acc = OmniClient("main", KEY)
    text = message or (
        f"omni.variational.io wants you to sign in with your Ethereum account:\n{acc.address}\n\n"
        "you agree to the VAR Airdrop Program Terms and Conditions"
    )
    sent = []

    async def call(method, path, **kwargs):
        if path == "/var_tos/accept":
            sent.append(kwargs["json"])
        if path == "/var_tos/status":
            return (SIGNED if sent else UNSIGNED).model_dump()
        return {"message": text, "nonce": "n1"}

    async def registered():
        return True

    async def acknowledgement():
        return ["Current first statement", "Current second statement"]

    monkeypatch.setattr(acc, "terms_acknowledgement", acknowledgement)
    monkeypatch.setattr(acc, "_call", call)
    monkeypatch.setattr(acc, "registered", registered)
    return acc, text, sent


def test_nothing_is_signed_without_consent(monkeypatch, capsys):
    acc, text, sent = make_client(monkeypatch)
    monkeypatch.setattr(app, "confirm", lambda _: False)
    asyncio.run(app.sign_terms(acc))

    out = capsys.readouterr().out
    assert sent == []
    assert text in out
    assert "Current first statement" in out and "Current second statement" in out


def test_consent_signs_the_shown_message(monkeypatch):
    acc, text, sent = make_client(monkeypatch)
    monkeypatch.setattr(app, "confirm", lambda _: True)
    asyncio.run(app.sign_terms(acc))

    assert [x["nonce"] for x in sent] == ["n1"]
    msg = encode_defunct(text=text)
    assert Account.recover_message(msg, signature=sent[0]["signature"]) == acc.address


def test_other_messages_are_refused(monkeypatch):
    acc, _, sent = make_client(monkeypatch, "Transfer everything")
    monkeypatch.setattr(app, "confirm", lambda _: True)
    with pytest.raises(ApiError):
        asyncio.run(app.sign_terms(acc))
    assert sent == []


def test_account_is_picked_by_number(monkeypatch):
    accs = [OmniClient("a", KEY), OmniClient("b", "0x" + "22" * 32)]
    monkeypatch.setattr("builtins.input", lambda _: "2")
    assert app.pick_account(accs) is accs[1]
    assert app.pick_account(accs[:1]) is accs[0]

    for x in ("", "0", "3", "b"):
        monkeypatch.setattr("builtins.input", lambda _, x=x: x)
        with pytest.raises(AppError):
            app.pick_account(accs)


def test_unavailable_acknowledgement_stops_before_signing(monkeypatch):
    acc, _, sent = make_client(monkeypatch)

    async def unavailable():
        raise ApiError("Missing statements")

    monkeypatch.setattr(acc, "terms_acknowledgement", unavailable)
    monkeypatch.setattr(app, "confirm", lambda _: pytest.fail("unexpected prompt"))
    with pytest.raises(ApiError, match="Missing statements"):
        asyncio.run(app.sign_terms(acc))
    assert not sent


def test_read_complete_acknowledgement_only():
    intro = 'text:"Register for the VAR Airdrop Program"},{text:"VAR Airdrop Program",links:x}'
    first = ',{bullet:!0,text:"First"}'
    second = ',{bullet:!0,text:"New \\"statement\\""}'
    source = intro + first + second + "];"
    assert parse_terms_acknowledgement(source) == ["First", 'New "statement"']
    for broken in (
        "",
        intro + "];",
        source[:-3],
        source + source,
        source.replace("First", r"\u001b"),
    ):
        with pytest.raises(ApiError):
            parse_terms_acknowledgement(broken)


@pytest.mark.parametrize(
    ("seconds", "key", "approved"),
    [(60, "n", False), (60, "\n", False), (60, "y", True), (60, None, True), (0, None, True)],
)
def test_auto_sign_decision(monkeypatch, seconds, key, approved):
    acc, _, sent = make_client(monkeypatch)
    timers = []

    async def countdown(label, delay, hint):
        timers.append(delay)
        return key

    monkeypatch.setattr(app, "countdown", countdown)
    monkeypatch.setattr(app, "validate_auto_sign", lambda *_: None)
    monkeypatch.setattr(app, "confirm", lambda _: pytest.fail("unexpected manual prompt"))
    asyncio.run(app.sign_terms(acc, auto_sign_after=seconds))
    assert timers == ([seconds] if seconds else [])
    assert len(sent) == int(approved)


def test_auto_sign_rejects_unrecognized_terms_without_prompt(monkeypatch):
    acc, _, sent = make_client(monkeypatch)
    with pytest.raises(ApiError, match="Review manually"):
        asyncio.run(app.sign_terms(acc, auto_sign_after=0))
    assert not sent
