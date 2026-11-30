import importlib.util
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "extended_points", Path(__file__).parents[1] / "scripts" / "extended-points.py"
)
assert spec is not None and spec.loader is not None
points = importlib.util.module_from_spec(spec)
spec.loader.exec_module(points)

USD, XTEN = 1, 428


def op(kind: str, amount: str, fee: str = "0", asset: int = USD) -> object:
    return points.ExtendedOperation(
        id=f"{kind}-{amount}-{asset}",
        kind=kind,
        asset=asset,
        created_at=datetime(2026, 11, 29, tzinfo=UTC),
        amount=Decimal(amount),
        fee=Decimal(fee),
    )


def test_spend_counts_only_collateral_operations():
    sub = points.SubAccount(id=1, index=0, name="Main account", equity=Decimal("0.01"))
    ops = [
        op("DEPOSIT", "42.011591"),
        op("DEPOSIT", "99.989999", "0.010001"),
        op("WITHDRAWAL", "-19.28", "0.015786"),
        op("WITHDRAWAL", "-86.14257", asset=XTEN),  # the airdrop, in tokens
        op("TRANSFER", "0.5"),
    ]
    points.apply_operations(sub, ops, {USD})
    assert sub.deposits == Decimal("142.00159")
    assert sub.withdrawals == Decimal("19.28")
    assert sub.transfers == Decimal("0.5")
    assert sub.spend == Decimal("142.00159") - Decimal("19.264214") - Decimal("0.01")
