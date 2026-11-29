import pytest

from lib import stark_crypto as sc

# Vectors from starknet-crypto (starknet-rs tag starknet/v0.17.0: ecdsa.rs, rfc6979.rs,
# pedersen_hash/mod.rs and test-data/*.json, generated from cairo-lang) and from
# x10xchange/stark-crypto-wrapper-py tests/test_key_generation_rust_integration.py.


def h(value: str) -> int:
    return int(value, 16)


@pytest.mark.parametrize(
    ("x", "y", "expected"),
    [
        (
            "03d937c035c878245caf64531a5756109c53068da139362728feb561405371cb",
            "0208a0a10250e382e1e4bbe2880906c2791bf6275695e02fbbc6aeff9cd8b31a",
            "030e480bed5fe53fa909cc0f8c4d99b8f9f2c016be4c41e13a4848797979c662",
        ),
        (
            "058f580910a6ca59b28927c08fe6c43e2e303ca384badc365795fc645d479d45",
            "078734f65a067be9bdb39de18434d71e79f7b6466a4b66bbd979ab9e7515fe0b",
            "068cc0b76cddd1dd4ed2301ada9b7c872b23875d5ff837b3a87993e0d9996b87",
        ),
    ],
)
def test_pedersen_hash(x, y, expected):
    assert sc.pedersen_hash(h(x), h(y)) == h(expected)


def test_pedersen_hash_refuses_values_outside_the_field():
    with pytest.raises(ValueError, match="outside the field"):
        sc.pedersen_hash(sc.FIELD_PRIME, 0)


@pytest.mark.parametrize(
    ("private", "public"),
    [
        (
            "03c1e9550e66958296d11b60f8e8e7a7ad990d07fa65d5f7652c4a6c87d4e3cc",
            "077a3b314db07c45076d11f62b6f9e748a39790441823307743cf00d6597ea43",
        ),
        ("12", "019661066e96a8b9f06a1d136881ee924dfb6a885239caa5fd3f87a54c6b25c4"),
        (
            "7eae185e1f41ec76d214d763f0592f194933622a9dd5f3d52d0209f71619c1a",
            "2b0160052e70176e5b0ff2a6eff90896ae07b732fc27219e36e077735abd57e",
        ),
        (
            "178047D3869489C055D7EA54C014FFB834A069C9595186ABE04EA4D1223A03F",
            "1895a6a77ae14e7987b9cb51329a5adfb17bd8e7c638f92d6892d76e51cebcf",
        ),
    ],
)
def test_public_key(private, public):
    assert sc.public_key(h(private)) == h(public)


def test_keypair_from_eth_signature():
    signature = (
        "0x9ef64d5936681edf44b4a7ad713f3bc24065d4039562af03fccf6a08d6996eab"
        "367df11439169b417b6a6d8ce81d409edb022597ce193916757c7d5d9cbf97301c"
    )
    private = sc.private_key_from_eth_signature(signature)
    assert private == h("7dbb2c8651cc40e1d0d60b45eb52039f317a8aa82798bda52eee272136c0c44")
    assert sc.public_key(private) == h(
        "78298687996aff29a0bbcb994e1305db082d084f85ec38bb78c41e6787740ec"
    )


@pytest.mark.parametrize(
    ("msg_hash", "private", "seed", "k"),
    [
        (
            "0080977da1148412a7976215729d396b72aec9e955498757a7b859281354b4b1",
            "03fa56dcdbe2fb6769a83786469faf589a3d1e31c66db8b0432f741a38cdeed1",
            "0776cc1aa4c66417a4923768b9d4a7cfca731e862e4972ed930d8f2ad45d352b",
            "0013480c97bb5861404aa16e1f97a99411ba8f4039b2d54de839dea5c9f0af47",
        ),
        (
            "00acf1ce22cb1f49d4fc7a6df93cd290d28f4c5a27888c9624b07cfa193de992",
            "06ad6342c62315862f51722808d2764a60824f9c5894105dffbb6478cfb06a95",
            "01314de4fcf69889ea0cdf4aefd1cc7732d1dfbdc6476066e3132c1609756bd0",
            "0687b462764b919fabefcb84fe77a4eae838f45b97f49b2d24fec995ff482c04",
        ),
        (
            "010b559a3b4dc1b7137d90521cb413b397ff07963214d128a92d65aec7182f68",
            "07e3184f4bef18f371bc53fc412dff1b30dbc94f758490fb8e2349bae647a642",
            "03fe27199aaad4e700559e2436a919f4de70def585a6deb2f4c087fdf6a27c1b",
            "00514de5048c11bf01f3dc98a131e0a3fde03d6269cdfab69d944c8281149184",
        ),
        (
            "058a8fc2bed05af3ae202f0ea4f6e724b6d3b1034382c7a2e1a3a06bd48bf7ea",
            "00efacf45682998e4748e853f13a789b4729be197353eb1b8063fd425e0576f8",
            "05a595cc1e2dcdb26e2ee3964aaa55090bff0c02be6980f098669bc8c87fb994",
            "0610bd4aec3a26b00331daee8baefc2ad9c94eab42d21384851a1c4fcd5c0483",
        ),
    ],
)
def test_rfc6979_nonce(msg_hash, private, seed, k):
    assert sc.generate_k(h(msg_hash), h(private), h(seed)) == h(k)


def test_verify_a_known_signature():
    r = h("0411494b501a98abd8262b0da1351e17899a0c4ef23dd2f96fec5ba847310b20")
    s = h("0405c3191ab3883ef2b763af35bc5f5d15b3b4e99461d70e84c654a351a7c81b")
    assert sc.verify(2, r, s, sc.GENERATOR)
    assert not sc.verify(3, r, s, sc.GENERATOR)


def test_sign_verifies_and_is_deterministic():
    private = h("03c1e9550e66958296d11b60f8e8e7a7ad990d07fa65d5f7652c4a6c87d4e3cc")
    msg_hash = sc.pedersen_hash(1, 2)
    r, s = sc.sign(msg_hash, private)
    assert sc.verify(msg_hash, r, s, sc.public_point(private))
    assert sc.sign(msg_hash, private) == (r, s)
    assert not sc.verify(msg_hash + 1, r, s, sc.public_point(private))


def test_sign_refuses_an_unsignable_hash():
    with pytest.raises(ValueError, match="not signable"):
        sc.sign(sc.ELEMENT_BOUND, 1)


# Poseidon vectors from starknet-crypto poseidon_hash.rs (generated from cairo-lang v0.11.0);
# SNIP-12 vectors from x10xchange rust-crypto-lib-base starknet_messages.rs and lib.rs.


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (
            (
                "b662f9017fa7956fd70e26129b1833e10ad000fd37b4d9f4e0ce6884b7bbe",
                "1fe356bf76102cdae1bfbdc173602ead228b12904c00dad9cf16e035468bea",
                "2",
            ),
            "75540825a6ecc5dc7d7c2f5f868164182742227f1367d66c43ee51ec7937a81",
        ),
        (
            ("9dad5d6f502ccbcb6d34ede04f0337df3b98936aaf782f4cc07d147e3a4fd6", "0", "1"),
            "11222854783f17f1c580ff64671bc3868de034c236f956216e8ed4ab7533455",
        ),
    ],
)
def test_hades_permutation(state, expected):
    assert sc.hades_permutation(*map(h, state))[0] == h(expected)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            [
                "9bf52404586087391c5fbb42538692e7ca2149bac13c145ae4230a51a6fc47",
                "40304159ee9d2d611120fbd7c7fb8020cc8f7a599bfa108e0e085222b862c0",
                "46286e4f3c450761d960d6a151a9c0988f9e16f8a48d4c0a85817c009f806a",
            ],
            "1ec38b38dc88bac7b0ed6ff6326f975a06a59ac601b417745fd412a5d38e4f7",
        ),
        (
            [
                "bdace8883922662601b2fd197bb660b081fcf383ede60725bd080d4b5f2fd3",
                "1eb1daaf3fdad326b959dec70ced23649cdf8786537cee0c5758a1a4229097",
                "869ca04071b779d6f940cdf33e62d51521e19223ab148ef571856ff3a44ff1",
                "533e6df8d7c4b634b1f27035c8676a7439c635e1fea356484de7f0de677930",
            ],
            "2520b8f910174c3e650725baacad4efafaae7623c69a0b5513d75e500f36624",
        ),
    ],
)
def test_poseidon_hash_many(values, expected):
    assert sc.poseidon_hash_many(map(h, values)) == h(expected)


def test_poseidon_refuses_values_outside_the_field():
    with pytest.raises(ValueError, match="outside the field"):
        sc.poseidon_hash_many([sc.FIELD_PRIME])


def test_type_selectors():
    assert sc.starknet_keccak(sc.DOMAIN_TYPE.encode()) == h(
        "1ff2f602e42168014d405a94f75e8a93d640751d71d16311266e140d8b0a210"
    )
    assert sc.starknet_keccak(sc.WITHDRAW_TYPE.encode()) == h(
        "250a5fa378e8b771654bd43dcb34844534f9d1e29e16b14760d7936ea7f4b1d"
    )


def test_short_string():
    assert sc.short_string("SN_MAIN") == int.from_bytes(b"SN_MAIN", "big")
    with pytest.raises(ValueError, match="longer than 31"):
        sc.short_string("x" * 32)


SEPOLIA = sc.StarknetDomain("Perpetuals", "v0", "SN_SEPOLIA", 1)


def test_domain_hash():
    expected = 2788850828067604540663615870177667078542240404906059806659101905868929188327
    assert sc.domain_hash(SEPOLIA) == expected


def test_withdrawal_hash():
    recipient = h("019ec96d4aea6fdc6f0b5f393fec3f186aefa8f0b8356f43d07b921ff48aa5da")
    assert sc.withdrawal_hash(recipient, 1, 4, 1000, 5, 123) == h(
        "04c22f625c59651e1219c60d03055f11f5dc23959929de35861548d86c0bc4ec"
    )
    with pytest.raises(ValueError, match="integer type"):
        sc.withdrawal_hash(recipient, 2**32, 4, 1000, 5, 123)


def test_withdrawal_message_hash():
    args = sc.withdrawal_hash(
        206642948138484946401984817000601902748248360221625950604253680558965863254,
        2,
        1386727789535574059419576650469753513512158569780862144831829362722992755422,
        1000,
        0,
        0,
    )
    public = h("5D05989E9302DCEBC74E241001E3E3AC3F4402CCF2F8E6F74B034B07AD6A904")
    expected = 2182119571682827544073774098906745929330860211691330979324731407862023927178
    assert sc.message_hash(SEPOLIA, public, args) == expected
