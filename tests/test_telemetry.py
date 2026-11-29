from decimal import Decimal
from itertools import pairwise

import pytest

from lib import evm, telemetry


@pytest.mark.parametrize(
    ("usd", "label"),
    [
        ("0", "<10"),
        ("9.99", "<10"),
        ("10", "10-15"),
        ("11.25", "10-15"),
        ("68", "68-100"),
        ("99.99", "68-100"),
        ("100", "100-150"),
        ("999", "680-1k"),
        ("1000", "1k-1.5k"),
        ("2200", "2.2k-3.3k"),
        ("99999", "68k-100k"),
        ("100000", "100k+"),
        ("2500000", "100k+"),
    ],
)
def test_usd_range(usd, label):
    assert telemetry.usd_range(Decimal(usd)) == label


def test_usd_ranges_step_at_most_one_and_a_half():
    assert len(telemetry.USD_RANGES) == 25
    assert all(b / a <= 1.5 for a, b in pairwise(telemetry.USD_BOUNDS))


def test_relay_telemetry_reports_route_kind_and_a_range_only():
    props = evm.relay_telemetry(evm.ARBITRUM, evm.BASE, Decimal("1234.56"))
    assert props == {"relay_route": "bridge", "relay_usd_range": "1k-1.5k"}
    assert evm.relay_telemetry(evm.ARBITRUM, evm.ARBITRUM, Decimal(11))["relay_route"] == "swap"
