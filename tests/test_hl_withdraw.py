import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "hl_withdraw", Path(__file__).parents[1] / "scripts" / "hl-withdraw.py"
)
assert spec and spec.loader
hl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hl)

KEY_A, KEY_B = "0x" + "11" * 32, "0x" + "22" * 32
ADDR_A = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"


def write(path: Path, name: str, key: str):
    path.write_text(f'[[accounts]]\nname = "{name}"\nprivkey = "{key}"\n')


@pytest.mark.parametrize("amount, want", [(None, "25.67"), (Decimal("10.009"), "10.00")])
def test_plan_amount(amount, want):
    assert str(hl.plan_amount(amount, Decimal("25.679"))) == want


@pytest.mark.parametrize("amount", ["0", "1", "-5", "25.68"])
def test_plan_amount_refuses(amount):
    with pytest.raises(SystemExit):
        hl.plan_amount(Decimal(amount), Decimal("25.67"))


def test_find_account(tmp_path):
    write(tmp_path / "a.toml", "main", KEY_A)
    write(tmp_path / "b.toml", "main", KEY_A)
    write(tmp_path / "0-solana.toml", "main", "5J3mBbAH58CpQ3Y5RNJpUKPE62SQ5tfcvU2JpbnkeyhfsYB1Jcn")
    assert hl.find_account("main", tmp_path).name == "main"
    assert hl.find_account(ADDR_A.lower(), tmp_path).name == "main"
    with pytest.raises(SystemExit, match="No EVM key"):
        hl.find_account("other", tmp_path)


def test_find_account_refuses_ambiguous_name(tmp_path):
    write(tmp_path / "a.toml", "main", KEY_A)
    write(tmp_path / "b.toml", "main", KEY_B)
    with pytest.raises(SystemExit, match="different keys"):
        hl.find_account("main", tmp_path)
    assert hl.find_account(ADDR_A, tmp_path).name == "main"
