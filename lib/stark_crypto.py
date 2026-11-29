# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Elliptic curves, now in slow motion
"""STARK curve ECDSA, Pedersen and Poseidon hashes, as Extended's `fast_stark_crypto` computes them.

Constants come from cairo-lang `pedersen_params.json` and `poseidon_utils.py`; signing follows
starknet-crypto, including its RFC 6979 nonces, so signatures match the official library bit
for bit. Off-chain messages are hashed as SNIP-12 revision 1 with Extended's Perpetuals types.
Pure Python and not constant-time: fine for signing a login, not for a hot signing loop.
"""

import hashlib
import hmac
from collections.abc import Iterable
from typing import NamedTuple

from eth_utils import keccak

FIELD_PRIME = 2**251 + 17 * 2**192 + 1
EC_ORDER = 0x0800000000000010FFFFFFFFFFFFFFFFB781126DCAE7B2321E66A241ADC64D2F
ALPHA = 1
BETA = 0x06F21413EFBE40DE150E596D72F7A8C5609AD26C15C915C1F4CDFCB99CEE9E89
ELEMENT_BOUND = 2**251  # signable messages and signature parts stay below it

type Point = tuple[int, int] | None  # None is the point at infinity

GENERATOR: Point = (
    0x01EF15C18599971B7BECED415A40F0C7DEACFD9B0D1819E03D723D8BC943CFCA,
    0x005668060AA49730B7BE4801DF46EC62DE53ECD11ABE43A32873000C36E8DC1F,
)
SHIFT_POINT: Point = (
    0x049EE3EBA8C1600700EE1B87EB599F16716B0B1022947733551FDE4050CA6804,
    0x03CA0CFE4B3BC6DDF346D49D06EA0ED34E621062C0E056C1D0405D266E10268A,
)
# Pedersen hash = shift + x_low * P0 + x_high * P1 + y_low * P2 + y_high * P3.
PEDERSEN_POINTS: tuple[Point, Point, Point, Point] = (
    (
        0x0234287DCBAFFE7F969C748655FCA9E58FA8120B6D56EB0C1080D17957EBE47B,
        0x03B056F100F96FB21E889527D41F4E39940135DD7A6C94CC6ED0268EE89E5615,
    ),
    (
        0x04FA56F376C83DB33F9DAB2656558F3399099EC1DE5E3018B7A6932DBA8AA378,
        0x03FA0984C931C9E38113E0C0E47E4401562761F92A7A23B45168F4E80FF5B54D,
    ),
    (
        0x04BA4CC166BE8DEC764910F75B45F74B40C690C74709E90F3AA372F0BD2D6997,
        0x0040301CF5C1751F4B971E46C4EDE85FCAC5C59A5CE5AE7C48151F27B24B219C,
    ),
    (
        0x054302DCB0E6CC1C6E44CCA8F61A63BB2CA65048D53FB325D36FF12C49A58202,
        0x01B77B3E37D13504B348046268D8AE25CE98AD783C25561A879DCC77E99C2426,
    ),
)
LOW_BITS = 248


def ec_add(a: Point, b: Point) -> Point:
    if a is None:
        return b
    if b is None:
        return a

    (x1, y1), (x2, y2) = a, b
    if x1 == x2:
        if (y1 + y2) % FIELD_PRIME == 0:
            return None
        slope = (3 * x1 * x1 + ALPHA) * pow(2 * y1, -1, FIELD_PRIME)
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, FIELD_PRIME)

    x3 = (slope * slope - x1 - x2) % FIELD_PRIME
    return x3, (slope * (x1 - x3) - y1) % FIELD_PRIME


def ec_mul(scalar: int, point: Point) -> Point:
    result: Point = None
    while scalar:
        if scalar & 1:
            result = ec_add(result, point)
        point = ec_add(point, point)
        scalar >>= 1
    return result


def pedersen_hash(x: int, y: int) -> int:
    point = SHIFT_POINT
    for value, (low, high) in ((x, PEDERSEN_POINTS[:2]), (y, PEDERSEN_POINTS[2:])):
        if not 0 <= value < FIELD_PRIME:
            raise ValueError("Pedersen input is outside the field")
        point = ec_add(point, ec_mul(value & (2**LOW_BITS - 1), low))
        point = ec_add(point, ec_mul(value >> LOW_BITS, high))
    assert point is not None
    return point[0]


def _be(value: int) -> bytes:
    # Minimal big-endian bytes, one zero byte for zero, as num-bigint encodes them.
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")


def private_key_from_eth_signature(signature: str) -> int:
    """Grind the signature's r into a STARK private key, as `fast_stark_crypto` does."""
    sig = signature.removeprefix("0x")
    if len(sig) < 64:
        raise ValueError("Invalid signature length")

    seed = int(sig[:64], 16)
    limit = 2**256 - 2**256 % EC_ORDER
    index = 0
    while True:
        key = int.from_bytes(hashlib.sha256(_be(seed) + _be(index)).digest(), "big")
        if key < limit:
            return key % EC_ORDER
        index += 1


def public_point(private_key: int) -> Point:
    if not 0 < private_key < EC_ORDER:
        raise ValueError("Private key is outside the curve order")
    return ec_mul(private_key, GENERATOR)


def public_key(private_key: int) -> int:
    point = public_point(private_key)
    assert point is not None
    return point[0]


def generate_k(msg_hash: int, private_key: int, seed: int | None = None) -> int:
    """RFC 6979 nonce over SHA-256 with starknet-crypto's 4-bit right shift."""
    x = private_key.to_bytes(32, "big")
    h = msg_hash.to_bytes(32, "big")
    extra = seed.to_bytes(32, "big").lstrip(b"\0") if seed else b""
    mac = lambda key, data: hmac.new(key, data, hashlib.sha256).digest()  # noqa: E731
    k, v = b"\0" * 32, b"\1" * 32
    for i in (b"\0", b"\1"):
        k = mac(k, v + i + x + h + extra)
        v = mac(k, v)

    while True:
        v = mac(k, v)
        nonce = int.from_bytes(v, "big") >> 4
        if 0 < nonce < EC_ORDER:
            return nonce
        k = mac(k, v + b"\0")
        v = mac(k, v)


def sign(msg_hash: int, private_key: int) -> tuple[int, int]:
    if not 0 <= msg_hash < ELEMENT_BOUND:
        raise ValueError("Message hash is not signable")

    seed = None
    while True:
        k = generate_k(msg_hash, private_key, seed)
        seed = 1 if seed is None else seed + 1
        point = ec_mul(k, GENERATOR)
        assert point is not None
        r = point[0]
        if not 0 < r < ELEMENT_BOUND:
            continue
        s = (r * private_key + msg_hash) * pow(k, -1, EC_ORDER) % EC_ORDER
        if 0 < s < ELEMENT_BOUND:
            return r, s


def verify(msg_hash: int, r: int, s: int, public: Point) -> bool:
    if not (0 <= msg_hash < ELEMENT_BOUND and 0 < r < ELEMENT_BOUND and 0 < s < EC_ORDER):
        return False

    w = pow(s, -1, EC_ORDER)
    point = ec_add(ec_mul(msg_hash * w % EC_ORDER, GENERATOR), ec_mul(r * w % EC_ORDER, public))
    return point is not None and point[0] == r


# Poseidon: the Hades permutation of 3 field elements with x^3 S-boxes and 8 full rounds
# around 83 partial ones; round key i, j is sha256(f"Hades{3 * i + j}") mod p.
FULL_ROUNDS = 8
PARTIAL_ROUNDS = 83
ROUND_KEYS = tuple(
    tuple(
        int.from_bytes(hashlib.sha256(f"Hades{3 * i + j}".encode()).digest(), "big") % FIELD_PRIME
        for j in range(3)
    )
    for i in range(FULL_ROUNDS + PARTIAL_ROUNDS)
)


def hades_permutation(a: int, b: int, c: int) -> tuple[int, int, int]:
    p = FIELD_PRIME
    partial = range(FULL_ROUNDS // 2, FULL_ROUNDS // 2 + PARTIAL_ROUNDS)
    for i, (k0, k1, k2) in enumerate(ROUND_KEYS):
        a, b, c = a + k0, b + k1, pow(c + k2, 3, p)
        if i not in partial:
            a, b = pow(a, 3, p), pow(b, 3, p)
        # The MDS matrix [[3, 1, 1], [1, -1, 1], [1, 1, -2]].
        a, b, c = (3 * a + b + c) % p, (a - b + c) % p, (a + b - 2 * c) % p
    return a, b, c


def poseidon_hash_many(values: Iterable[int]) -> int:
    """Sponge over the permutation with rate 2: pad with 1, then 0 to an even length."""
    items = [*values, 1]
    if any(not 0 <= x < FIELD_PRIME for x in items):
        raise ValueError("Poseidon input is outside the field")
    if len(items) % 2:
        items.append(0)

    a = b = c = 0
    for x, y in zip(items[::2], items[1::2], strict=True):
        a, b, c = hades_permutation((a + x) % FIELD_PRIME, (b + y) % FIELD_PRIME, c)
    return a


def starknet_keccak(data: bytes) -> int:
    """Keccak-256 cut to 250 bits, as Cairo's `selector!` computes a type hash."""
    return int.from_bytes(keccak(data), "big") & (2**250 - 1)


def short_string(text: str) -> int:
    """A Cairo short string: up to 31 ASCII characters as one big-endian felt."""
    data = text.encode("ascii")
    if len(data) > 31:
        raise ValueError(f"Short string is longer than 31 characters: {text!r}")
    return int.from_bytes(data, "big")


class StarknetDomain(NamedTuple):
    name: str
    version: str
    chain_id: str
    revision: int


DOMAIN_TYPE = (
    '"StarknetDomain"("name":"shortstring","version":"shortstring",'
    '"chainId":"shortstring","revision":"shortstring")'
)
WITHDRAW_TYPE = (
    '"WithdrawArgs"("recipient":"ContractAddress","position_id":"PositionId",'
    '"collateral_id":"AssetId","amount":"u64","expiration":"Timestamp","salt":"felt")'
    '"PositionId"("value":"u32")"AssetId"("value":"felt")"Timestamp"("seconds":"u64")'
)


def domain_hash(domain: StarknetDomain) -> int:
    return poseidon_hash_many(
        [
            starknet_keccak(DOMAIN_TYPE.encode()),
            short_string(domain.name),
            short_string(domain.version),
            short_string(domain.chain_id),
            domain.revision,
        ]
    )


def withdrawal_hash(
    recipient: int, position_id: int, collateral_id: int, amount: int, expiration: int, salt: int
) -> int:
    """The `WithdrawArgs` struct hash; nested single-field structs hash as their value."""
    if not 0 <= position_id < 2**32 or not 0 <= amount < 2**64 or not 0 <= expiration < 2**64:
        raise ValueError("Withdrawal field is outside its integer type")
    selector = starknet_keccak(WITHDRAW_TYPE.encode())
    return poseidon_hash_many(
        [selector, recipient, position_id, collateral_id, amount, expiration, salt]
    )


def message_hash(domain: StarknetDomain, public: int, struct_hash: int) -> int:
    """The SNIP-12 hash a STARK key signs for an off-chain message."""
    return poseidon_hash_many(
        [short_string("StarkNet Message"), domain_hash(domain), public, struct_hash]
    )
