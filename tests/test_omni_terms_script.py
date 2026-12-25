import asyncio
import runpy
from pathlib import Path

import pytest

from apps import omni
from clients.omni import OmniClient, OmniTermsStatus
from lib.errors import AppError

run = runpy.run_path(str(Path(__file__).parents[1] / "scripts/omni-terms.py"))["run"]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return omni.OmniConfig.model_validate(
        {
            "symbols": ["BTC"],
            "trade_size_pct": 0.5,
            "trade_duration": {"min": "1m", "max": "2m"},
            "trade_cooldown": {"min": "1m", "max": "2m"},
            "accounts": [
                {"name": name, "privkey": "0x" + key * 32, "enabled": name != "off"}
                for name, key in [("a", "11"), ("off", "22"), ("b", "33"), ("c", "44")]
            ],
        }
    )


def test_each_account_needs_its_own_consent(cfg, monkeypatch, capsys):
    cfg.accounts.append(cfg.accounts[0].model_copy(update={"name": "alias"}))
    cfg.accounts.append(cfg.accounts[2].model_copy(update={"name": "other"}))
    accepted = []
    prompts = []
    answers = iter([True, True, False, True])

    async def registered(acc):
        return True

    async def status(acc):
        at = "2026-12-25T00:00:00Z" if acc.name in accepted else None
        return OmniTermsStatus.model_validate({"required": True, "signed_at": at})

    async def acknowledgement(acc):
        return ["Current statement"]

    async def message(acc):
        return acc.address, acc.name

    async def accept(acc, message, nonce):
        assert (message, nonce) == (acc.address, acc.name)
        accepted.append(acc.name)

    def confirm(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(OmniClient, "registered", registered)
    monkeypatch.setattr(OmniClient, "terms_status", status)
    monkeypatch.setattr(OmniClient, "terms_acknowledgement", acknowledgement)
    monkeypatch.setattr(OmniClient, "terms_message", message)
    monkeypatch.setattr(OmniClient, "accept_terms", accept)
    monkeypatch.setattr(omni, "confirm", confirm)
    waits = []

    async def sleep(seconds):
        waits.append((len(prompts), seconds))

    monkeypatch.setitem(run.__globals__, "wait_between_accounts", sleep)
    asyncio.run(run(cfg, "sign", None))
    assert [count for count, _ in waits] == [1, 2, 3]
    assert all(120 <= seconds <= 240 for _, seconds in waits)
    assert len(prompts) == 4
    assert accepted == ["a", "off", "c"]
    out = capsys.readouterr().out
    assert "Wallets: 4/4 | signed: 3, declined: 1 | duplicates: 2" in out
    assert "Skipping alias: same wallet as a" in out


def test_sign_named_account_disabled_for_trading(cfg, monkeypatch):
    visited = []

    async def sign(acc, *, auto_sign_after):
        visited.append(acc.name)
        return "declined", None

    monkeypatch.setitem(run.__globals__, "sign_terms", sign)
    asyncio.run(run(cfg, "sign", ["off"]))
    assert visited == ["off"]


def test_validate_all_names_before_signing(cfg, monkeypatch):
    monkeypatch.setitem(
        run.__globals__, "sign_terms", lambda *_args, **_kwargs: pytest.fail("unexpected signing")
    )
    with pytest.raises(AppError, match="unknown"):
        asyncio.run(run(cfg, "sign", ["a", "unknown"]))


@pytest.mark.parametrize(
    ("names", "expected"),
    [(None, ["a", 9, "off", 9, "b", 9, "c"]), (["c"], ["c"]), (["b", "b", "a"], ["b", 9, "a"])],
)
def test_check_waits_only_between_accounts(cfg, names, expected, monkeypatch):
    events = []

    async def registered(acc):
        events.append(acc.name)
        return False

    async def sleep(seconds):
        events.append(seconds)

    monkeypatch.setattr(OmniClient, "registered", registered)
    monkeypatch.setitem(run.__globals__, "wait_between_accounts", sleep)
    asyncio.run(run(cfg, "check", names, 9))
    assert events == expected


@pytest.mark.parametrize(
    "args", [["check"], ["sign", "a", "--all"], ["check", "a", "--delay", "0"]]
)
def test_invalid_options_stop_before_loading_config(args, monkeypatch):
    monkeypatch.setattr("sys.argv", ["omni-terms.py", *args])
    with pytest.raises(SystemExit) as exc:
        run.__globals__["main"]()
    assert exc.value.code == 2


def test_check_counts_errors_separately_and_keeps_first_alias(cfg, monkeypatch, capsys):
    cfg.accounts.append(cfg.accounts[0].model_copy(update={"name": "alias"}))
    calls = []

    async def registered(acc):
        calls.append(acc.name)
        if acc.name == "b":
            raise TimeoutError
        return acc.name != "off"

    async def status(acc):
        at = "2026-12-25T00:00:00Z" if acc.name == "alias" else None
        return OmniTermsStatus.model_validate({"required": True, "signed_at": at})

    async def sleep(seconds):
        calls.append(seconds)

    monkeypatch.setattr(OmniClient, "registered", registered)
    monkeypatch.setattr(OmniClient, "terms_status", status)
    monkeypatch.setitem(run.__globals__, "wait_between_accounts", sleep)
    with pytest.raises(AppError, match="Failed accounts: 1"):
        asyncio.run(run(cfg, "check", ["alias", "off", "a", "b", "c"], 5))
    assert calls == ["alias", 5, "off", 5, "b", 5, "c"]
    out = capsys.readouterr().out
    assert "Signed at" in out
    assert (
        "Wallets: 4/4 | signed: 1, not registered: 1, error: 1, not signed: 1 | duplicates: 1"
        in out
    )


def test_resume_and_force_refresh(cfg, monkeypatch, capsys):
    events = []

    async def check(acc):
        events.append(acc.name)
        return "not signed", None

    async def wait(seconds):
        events.append(seconds)

    monkeypatch.setitem(run.__globals__, "check_terms", check)
    monkeypatch.setitem(run.__globals__, "wait_between_accounts", wait)
    asyncio.run(run(cfg, "check", ["b"]))
    events.clear()
    capsys.readouterr()
    asyncio.run(run(cfg, "check", ["a", "b", "c"], 7))
    assert events == ["a", 7, "c"]
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith("[2/3] b ") and line.endswith("not signed (cached)") for line in out)
    assert any(line.startswith("[3/3] c ") and line.endswith("not signed") for line in out)

    events.clear()
    asyncio.run(run(cfg, "check", ["a", "b", "c"], 7))
    assert not events
    asyncio.run(run(cfg, "check", ["a", "b"], 7, force=True))
    assert events == ["a", 7, "b"]


def test_sign_rechecks_unsigned_wallets_and_updates_cache(cfg, monkeypatch):
    from datetime import UTC, datetime

    signed = datetime.now(UTC)
    calls = []

    async def check(acc):
        calls.append(acc.name)
        return ("signed", signed) if acc.name == "a" else ("not signed", None)

    async def sign(acc, *, auto_sign_after):
        assert auto_sign_after is None
        calls.append(acc.name)
        return "signed", signed

    async def unexpected_wait(seconds):
        pytest.fail("Only one live account")

    monkeypatch.setitem(run.__globals__, "check_terms", check)
    monkeypatch.setitem(run.__globals__, "sign_terms", sign)
    monkeypatch.setitem(run.__globals__, "wait_between_accounts", unexpected_wait)
    asyncio.run(run(cfg, "check", ["a"]))
    asyncio.run(run(cfg, "check", ["b"]))
    asyncio.run(run(cfg, "sign", ["a", "b"]))
    asyncio.run(run(cfg, "sign", ["a", "b"]))
    assert calls == ["a", "b", "b"]


def test_errors_are_retried_and_success_expires_after_one_hour(cfg, monkeypatch):
    from types import SimpleNamespace

    now = 100
    calls = []

    async def check(acc):
        calls.append(now)
        if len(calls) == 1:
            raise TimeoutError
        return "not signed", None

    monkeypatch.setitem(run.__globals__, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setitem(run.__globals__, "check_terms", check)
    with pytest.raises(AppError, match="Failed accounts"):
        asyncio.run(run(cfg, "check", ["a"]))
    asyncio.run(run(cfg, "check", ["a"]))
    now += 3599
    asyncio.run(run(cfg, "check", ["a"]))
    now += 1
    asyncio.run(run(cfg, "check", ["a"]))
    assert calls == [100, 100, 3700]


@pytest.mark.parametrize(
    "args",
    [
        ["check", "a", "--auto-sign-after", "60"],
        ["sign", "a", "--auto-sign-after", "-1"],
        ["sign", "a", "--auto-sign-after", "300"],
        ["sign", "a", "--auto", "0"],
    ],
)
def test_auto_sign_options_require_explicit_valid_delay(args, monkeypatch):
    monkeypatch.setattr("sys.argv", ["omni-terms.py", *args])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    with pytest.raises(SystemExit) as exc:
        run.__globals__["main"]()
    assert exc.value.code == 2
