from decimal import Decimal

import pytest

from lib import evm, telemetry


@pytest.mark.parametrize(
    ("usd", "label"),
    [
        ("0", "<10"),
        ("9.99", "<10"),
        ("10", "10-30"),
        ("11.25", "10-30"),
        ("299.99", "100-300"),
        ("999", "300-1k"),
        ("1000", "1k-3k"),
        ("99999", "30k-100k"),
        ("100000", "100k+"),
        ("2500000", "100k+"),
    ],
)
def test_usd_range(usd, label):
    assert telemetry.usd_range(Decimal(usd)) == label


def test_relay_telemetry_reports_networks_and_a_range_only():
    props = evm.relay_telemetry(evm.ARBITRUM, evm.BASE, Decimal("1234.56"))
    assert props == {
        "relay_route": "bridge",
        "relay_origin_chain": "arb",
        "relay_destination_chain": "base",
        "relay_usd_range": "1k-3k",
    }
    assert evm.relay_telemetry(evm.ARBITRUM, evm.ARBITRUM, Decimal(11))["relay_route"] == "swap"
