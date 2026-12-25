"""The door MAC, unlock seal, reply MAC and PIN hash, against
protocol/vectors/unlock.json."""

import base64
import json

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
import pytest

from custom_components.perch import crypto
from custom_components.perch.const import (
    DOOR_LABEL,
    UNLOCK_LABEL,
    UNLOCK_REPLY_LABEL,
)
from custom_components.perch.door import Session

from .schema import PROTOCOL

VEC = json.loads((PROTOCOL / "vectors" / "unlock.json").read_text())
IN, OUT = VEC["inputs"], VEC["outputs"]
h = bytes.fromhex
CHALLENGE, HASH = h(IN["challenge"]), h(OUT["credential_hash"])
CASES = ["with_pin", "without_pin"]


def _keys():
    tv = X25519PrivateKey.from_private_bytes(h(IN["tv_private_key"]))
    server = X25519PrivateKey.from_private_bytes(h(IN["server_ephemeral_private_key"]))
    eph = X25519PrivateKey.from_private_bytes(h(IN["unlock_ephemeral_private_key"]))
    return tv, server, eph


def _session():
    tv, server, _ = _keys()
    return Session(server, CHALLENGE, tv.public_key().public_bytes_raw(), OUT["credential_hash"])


def test_shared_values():
    tv, server, eph = _keys()
    assert crypto.credential_hash(h(IN["credential"])) == OUT["credential_hash"]
    assert tv.public_key().public_bytes_raw().hex() == OUT["tv_public_key"]
    assert server.public_key().public_bytes_raw().hex() == OUT["server_key"]
    assert eph.public_key().public_bytes_raw().hex() == OUT["unlock_ephemeral_public_key"]
    assert eph.exchange(server.public_key()).hex() == OUT["shared"]
    assert tv.exchange(server.public_key()).hex() == OUT["static_shared"]
    assert (h(OUT["shared"]) + h(OUT["static_shared"]) + HASH).hex() == OUT["ikm"]


def test_door_mac():
    key = _session().key(DOOR_LABEL)
    assert key.hex() == OUT["door_key"]
    door, name = IN["door_id"], IN["door_name"]
    assert crypto.door_mac(key, door, name, True).hex() == OUT["door_mac_pin_required"]
    assert crypto.door_mac(key, door, name, False).hex() == OUT["door_mac_no_pin"]
    accented = OUT["door_name_accented"]
    assert len(accented.encode()) > len(accented)  # the length is in bytes
    assert crypto.door_mac(key, door, accented, True).hex() == OUT["door_mac_accented_name"]
    assert (
        base64.b64encode(crypto.door_mac(key, door, name, True)).decode()
        == OUT["door_mac_pin_required_base64"]
    )


@pytest.mark.parametrize("case", CASES)
def test_seal_and_open(case):
    tv, server, eph = _keys()
    vec = OUT[case]
    tv_pub, server_pub = tv.public_key().public_bytes_raw(), server.public_key().public_bytes_raw()
    eph_pub = eph.public_key().public_bytes_raw()
    assert (UNLOCK_LABEL + eph_pub + server_pub + tv_pub).hex() == OUT["info"]
    key = crypto.unlock_key(
        h(OUT["shared"]), h(OUT["static_shared"]), HASH, CHALLENGE, eph_pub, server_pub, tv_pub
    )
    assert key.hex() == OUT["key"]
    cid, door, ring = IN["command_id"], IN["door_id"], IN["ring_id"]
    assert crypto.unlock_aad(CHALLENGE, cid, door, ring).hex() == OUT["aad"]
    assert vec["pin"].encode().ljust(16, b"\0").hex() == vec["plaintext"]
    sealed = crypto.seal_unlock(
        vec["pin"], server_pub, h(IN["credential"]), CHALLENGE, tv, cid, door, ring,
        ephemeral=eph, aead_nonce=h(IN["unlock_aead_nonce"]),
    )
    assert sealed.hex() == vec["sealed"]
    assert base64.b64encode(sealed).decode() == vec["sealed_base64"]
    assert (
        crypto.open_unlock(
            server, OUT["credential_hash"], CHALLENGE, tv_pub, cid, door, ring, sealed
        )
        == vec["pin"]
    )


@pytest.mark.parametrize("name", sorted(OUT["reply_mac_base64"]))
def test_reply_mac(name):
    key = _session().key(UNLOCK_REPLY_LABEL)
    assert key.hex() == OUT["reply_key"]
    called = name in ("unlocked", "locked", "jammed", "unknown")
    mac = crypto.reply_mac(
        key,
        h(OUT["with_pin"]["sealed"]),
        IN["command_id"],
        called,
        None if called else name,
        name if called else "unknown",
    )
    assert base64.b64encode(mac).decode() == OUT["reply_mac_base64"][name]


def _open(**change):
    tv, server, _ = _keys()
    args = {
        "server_private": server,
        "stored_hash": OUT["credential_hash"],
        "challenge": CHALLENGE,
        "tv_pub": tv.public_key().public_bytes_raw(),
        "command_id": IN["command_id"],
        "door_id": IN["door_id"],
        "ring_id": IN["ring_id"],
        "sealed": h(OUT["with_pin"]["sealed"]),
    }
    return crypto.open_unlock(**(args | change))


def test_open_is_bound_to_the_connection_command_door_ring_and_tv():
    assert _open() == OUT["with_pin"]["pin"]
    assert _open(command_id=IN["command_id"] + 1) is None
    assert _open(door_id="lock.back_door") is None
    assert _open(ring_id="another") is None
    assert _open(challenge=b"\x01" * 32) is None
    assert _open(stored_hash="00" * 32) is None
    assert _open(tv_pub=X25519PrivateKey.generate().public_key().public_bytes_raw()) is None


def test_open_fails_for_any_flipped_bit_or_wrong_length():
    sealed = h(OUT["with_pin"]["sealed"])
    for i in range(0, len(sealed), 7):
        bad = bytearray(sealed)
        bad[i] ^= 1
        assert _open(sealed=bytes(bad)) is None
    assert _open(sealed=sealed[:-1]) is None
    assert _open(sealed=sealed + b"\0") is None
    assert _open(sealed=b"\0" * 32 + sealed[32:]) is None  # low-order key


@pytest.mark.parametrize(
    ("pin", "ok"),
    [("123456", True), ("123456789012", True), ("12345", False),
     ("1234567890123", False), ("12345a", False), ("١٢٣٤٥٦", False),
     ("123456\n", False), ("", False)],
)
def test_valid_pin(pin, ok):
    assert crypto.valid_pin(pin) is ok


@pytest.mark.parametrize("cid", [0, 2**63])
def test_aad_refuses_ids_outside_the_range(cid):
    with pytest.raises(ValueError):
        crypto.unlock_aad(b"x" * 32, cid, "d", "r")


def test_pin_hash_is_salted_slow_and_checks():
    first, second = crypto.hash_pin("482916"), crypto.hash_pin("482916")
    assert first != second
    assert first.startswith("scrypt$16384$8$1$")
    assert "482916" not in first
    assert crypto.verify_pin("482916", first)
    assert not crypto.verify_pin("482917", first)
    assert not crypto.verify_pin("4829160", first)


@pytest.mark.parametrize(
    "stored",
    [None, "", "scrypt$x", "bcrypt$16384$8$1$AAAA$AAAA",
     "scrypt$1048576$8$1$c2FsdA==$" + base64.b64encode(b"\0" * 32).decode()],
)
def test_malformed_stored_hash_never_matches(stored):
    assert crypto.verify_pin("482916", stored) is False
