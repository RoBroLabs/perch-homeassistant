"""`perch/unlock`: every check in order, the ring, the PIN and its lockouts, the
lock's answer, the manifest's door, the logbook, the phone notice and options."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import hmac
import logging
import threading
from unittest.mock import patch

import pytest

from homeassistant.components.lock import DATA_COMPONENT, DOMAIN as LOCK_DOMAIN, LockEntity
from homeassistant.core import ServiceCall, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.perch import crypto
from custom_components.perch.access import Origin
from custom_components.perch.commands import run_command
from custom_components.perch.const import DOOR_LABEL, UNLOCK_REPLY_LABEL
from custom_components.perch.door import Ring, Session
from custom_components.perch.runtime import get_runtime

from .schema import validate
from .test_endpoint import client, recv, world  # noqa: F401 - fixtures

PIN = "13572468"
WRONG = "86427531"
BELL = "binary_sensor.bell"
LOCK = "lock.front_door"


class FakeLock:
    """`lock.unlock` for one fake lock. `then` is the state it reports."""

    def __init__(self, hass) -> None:
        self.hass = hass
        self.calls: list[ServiceCall] = []
        self.then: str | None = "unlocked"
        self.error: Exception | None = None
        self.hold: asyncio.Event | None = None
        self.set("locked")
        hass.services.async_register("lock", "unlock", self.unlock)

    def set(self, state: str, **attrs) -> None:
        self.hass.states.async_set(LOCK, state, {"friendly_name": "Front door", **attrs})

    async def unlock(self, call: ServiceCall) -> None:
        self.calls.append(call)
        if self.hold:
            await self.hold.wait()
        if self.error:
            raise self.error
        if self.then:
            self.set(self.then)


async def _setup(hass, world, **options):
    pin_hash = await hass.async_add_executor_job(crypto.hash_pin, PIN)
    merged = {
        **world.entry.options,
        "doorbell": BELL,
        "door_enabled": True,
        "door_lock": LOCK,
        "door_pin_required": True,
        "door_pin_hash": pin_hash,
        "notify_services": ["notify.mobile_app_phone"],
        **options,
    }
    hass.config_entries.async_update_entry(world.entry, options=merged)
    await hass.async_block_till_done()


async def _allow(hass, world, tv_id, allowed=True):
    sub = next(s for s in world.entry.subentries.values() if s.data["tv_id"] == tv_id)
    hass.config_entries.async_update_subentry(
        world.entry, sub, data={**sub.data, "door_allowed": allowed}
    )
    await hass.async_block_till_done()


@pytest.fixture
async def house(hass, world):
    world.lock = FakeLock(hass)
    hass.states.async_set(BELL, "off")
    phone: list[str] = []

    async def notify(call: ServiceCall) -> None:
        phone.append(call.data["message"])

    hass.services.async_register("notify", "mobile_app_phone", notify)
    await _setup(hass, world)
    await _allow(hass, world, "tv_a")
    logbook: list[dict] = []
    hass.bus.async_listen(
        "logbook_entry", callback(lambda e: logbook.append(dict(e.data)))
    )
    world.phone, world.logbook = phone, logbook
    return world


class Link:
    """One authenticated connection, doing what the TV does."""

    def __init__(self, hass, ws, tv, required) -> None:
        self.hass, self.ws, self.tv = hass, ws, tv
        self.server_key = base64.b64decode(required["server_key"])
        self.challenge = base64.b64decode(required["challenge"])
        self.cid = 0

    def key(self, label):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

        shared = self.tv.priv.exchange(X25519PublicKey.from_public_bytes(self.server_key))
        return crypto.session_key(
            label, shared, bytes.fromhex(self.tv.hash), self.challenge,
            self.server_key, self.tv.pub,
        )

    def seal(self, pin, cid, ring_id, door_id=LOCK, **kw):
        return crypto.seal_unlock(
            pin, self.server_key, kw.pop("credential", self.tv.credential),
            self.challenge, self.tv.priv, cid, door_id, ring_id, **kw,
        )

    def ring_id(self):
        ring = get_runtime(self.hass).hub.last_ring
        return ring.id if ring else "no-ring-yet"

    def frame(self, pin=PIN, *, cid=None, door_id=LOCK, ring_id=None, sealed=None, **extra):
        if cid is None:
            self.cid += 1
            cid = self.cid
        ring_id = ring_id or self.ring_id()
        sealed = sealed or self.seal(pin, cid, ring_id, door_id)
        frame = {
            "id": cid, "type": "perch/unlock", "door_id": door_id, "ring_id": ring_id,
            "sealed": base64.b64encode(sealed).decode(),
        }
        validate("UnlockCommandFrame", frame)
        return {**frame, **extra}

    async def send(self, frame):
        await self.ws.send_json(frame)
        data = await recv(self.ws)
        assert data["id"] == frame["id"]
        if not data["success"]:
            validate("ErrorResultFrame", data)
            return data
        validate("UnlockResultFrame", data)
        result = data["result"]
        expected = crypto.reply_mac(
            self.key(UNLOCK_REPLY_LABEL), base64.b64decode(frame["sealed"]), frame["id"],
            result["opened"], result["refusal"], result["lock_state"],
        )
        assert hmac.compare_digest(base64.b64decode(result["mac"]), expected)
        return data

    async def unlock(self, pin=PIN, **kw):
        return await self.send(self.frame(pin, **kw))

    async def answer(self, pin=PIN, **kw):
        """(opened, refusal, lock_state)."""
        data = await self.unlock(pin, **kw)
        assert data["success"], data
        r = data["result"]
        return r["opened"], r["refusal"], r["lock_state"]

    async def refusal(self, pin=PIN, **kw):
        opened, refusal, _ = await self.answer(pin, **kw)
        assert opened is (refusal is None)
        return refusal

    async def code(self, pin=PIN, **kw):
        data = await self.unlock(pin, **kw)
        assert not data["success"], data
        return data["error"]["code"]

    async def manifest(self):
        self.cid += 1
        await self.ws.send_json({"id": self.cid, "type": "perch/manifest"})
        return (await recv(self.ws, "ManifestResultFrame"))["result"]


async def link(hass, client, tv):
    ws = await client.ws_connect("/api/perch/ws")
    required = await recv(ws, "AuthRequiredFrame")
    await ws.send_json(tv.auth_frame(required))
    await recv(ws, "AuthOkFrame")
    return Link(hass, ws, tv, required)


async def ring(hass):
    hass.states.async_set(BELL, "on")
    await hass.async_block_till_done()
    hass.states.async_set(BELL, "off")
    await hass.async_block_till_done()


def state(hass):
    return get_runtime(hass).door.state


def end_lockout(hass):
    state(hass).locked_until = dt_util.utcnow().timestamp() - 1


async def reload(hass, entry):
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


# --- success ----------------------------------------------------------------------


async def test_unlocks_with_a_ring_and_the_pin(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    events = []
    hass.bus.async_listen("call_service", callback(lambda e: events.append(e)))
    await ring(hass)
    assert await tv.answer() == (True, None, "unlocked")
    await hass.async_block_till_done()
    (call,) = house.lock.calls
    assert (call.domain, call.service) == ("lock", "unlock")
    assert call.data == {"entity_id": LOCK}  # no code is ever sent
    assert call.context.user_id is None
    assert {e.data["service"] for e in events if e.data["domain"] == "lock"} == {"unlock"}
    assert house.logbook[-1]["message"] == "Lounge TV unlocked the door"
    assert house.logbook[-1]["entity_id"] == LOCK
    assert house.phone == ["Lounge TV unlocked the door from Perch."]


async def test_doorbell_event_names_each_ring(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    tv.cid += 1
    await tv.ws.send_json({"id": tv.cid, "type": "perch/subscribe", "topics": ["doorbell"]})
    await recv(tv.ws, "SubscribeResultFrame")
    ids = []
    for _ in range(2):
        await ring(hass)
        data = (await recv(tv.ws, "DoorbellEventFrame"))["event"]["data"]
        ids.append(data["ring_id"])
    assert ids[0] != ids[1]
    assert all(len(bytes.fromhex(i)) == 16 for i in ids)
    # Only the newest ring counts.
    assert await tv.refusal(ring_id=ids[0]) == "no_ring"
    assert await tv.refusal(ring_id=ids[1]) is None


async def test_real_lock_entity(hass, client, house):
    """Through Home Assistant's own lock platform, including its code refusal."""

    class Lock(LockEntity):
        entity_id = "lock.real"
        _attr_name = "Real lock"
        _attr_is_locked = True
        unlocked_with: list = []

        async def async_unlock(self, **kwargs):
            self.unlocked_with.append(kwargs)
            self._attr_is_locked = False
            self.async_write_ha_state()

    hass.services.async_remove("lock", "unlock")
    assert await async_setup_component(hass, LOCK_DOMAIN, {})
    lock = Lock()
    await hass.data[DATA_COMPONENT].async_add_entities([lock])
    await _setup(hass, house, door_lock=lock.entity_id)
    tv = await link(hass, client, house.tv_a)

    # The entity asks for a code although its state does not say so: the service
    # call is refused, and the ring is not used up.
    lock._attr_code_format = r"^\d{4}$"
    await ring(hass)
    assert await tv.refusal(door_id=lock.entity_id) == "lock_needs_code"
    assert await tv.refusal(door_id=lock.entity_id) == "lock_needs_code"
    assert lock.unlocked_with == [] and house.phone == []
    assert house.logbook[-1]["message"] == "Lounge TV was refused: the lock needs a code"

    lock._attr_code_format = None
    assert await tv.answer(door_id=lock.entity_id) == (True, None, "unlocked")
    assert lock.unlocked_with == [{}]


# --- the checks, in order ---------------------------------------------------------


async def test_each_refusal_in_order(hass, client, house):
    """Everything is wrong at once; each fix reveals the next check's answer."""
    await _setup(hass, house, door_enabled=False)
    await _allow(hass, house, "tv_a", False)
    state(hass).locked_until = dt_util.utcnow().timestamp() + 600
    house.lock.set("unavailable")
    with patch("custom_components.perch.endpoint.request_origin", return_value=Origin.REMOTE):
        far = await link(hass, client, house.tv_a)
        assert await far.refusal() == "not_local"
    tv = await link(hass, client, house.tv_a)
    assert await tv.refusal() == "disabled"
    await _setup(hass, house)
    assert await tv.refusal() == "not_allowed"
    await _allow(hass, house, "tv_a")
    assert await tv.refusal() == "locked_out"
    end_lockout(hass)
    assert await tv.refusal() == "no_ring"
    await ring(hass)
    bad_seal = bytes(76)
    assert await tv.refusal(sealed=bad_seal) == "door_unavailable"
    house.lock.set("locked", code_format="^\\d{4}$")
    assert await tv.refusal(sealed=bad_seal) == "lock_needs_code"
    house.lock.set("locked")
    assert await tv.code(sealed=bad_seal) == "invalid_format"
    assert await tv.code("") == "invalid_format"  # a PIN is required
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal() is None
    assert len(house.lock.calls) == 1
    await hass.async_block_till_done()
    assert len(house.logbook) == 11
    assert all(e["message"].startswith("Lounge TV ") for e in house.logbook)
    assert len(house.phone) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"door_enabled": False},
        {"door_lock": None},
        {"door_pin_hash": None},
        {"doorbell": ""},
    ],
)
async def test_disabled_until_fully_set_up(hass, client, house, change):
    await _setup(hass, house, **change)
    tv = await link(hass, client, house.tv_a)
    assert "doors" not in await tv.manifest()
    get_runtime(hass).hub.last_ring = Ring("r1", dt_util.utcnow())
    assert await tv.refusal() == "disabled"
    assert house.lock.calls == []


async def test_no_door_configured_refuses_and_keeps_the_connection(hass, client, world):
    tv = await link(hass, client, world.tv_a)
    assert await tv.answer() == (False, "disabled", "unknown")
    manifest = await tv.manifest()
    assert manifest["tv_id"] == "tv_a" and "doors" not in manifest
    assert await tv.refusal() == "disabled"


async def test_let_in_is_withdrawn(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    await tv.ws.send_json({"id": 1, "type": "perch/let_in", "sealed_pin": "A" * 102 + "=="})
    assert (await recv(tv.ws, "ErrorResultFrame"))["error"]["code"] == "not_supported_yet"
    assert (await tv.manifest())["let_in_available"] is False
    assert house.lock.calls == []


async def test_replayed_and_lower_ids(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    refused = tv.frame(cid=5)
    assert (await tv.send(refused))["result"]["refusal"] == "no_ring"
    await ring(hass)
    # A refused request used up its id.
    assert (await tv.send(refused))["error"]["code"] == "invalid_format"
    assert await tv.code(cid=5) == "invalid_format"
    assert await tv.code(cid=4) == "invalid_format"
    # So did a badly formed one.
    await tv.ws.send_json(
        {"id": 9, "type": "perch/unlock", "door_id": LOCK, "ring_id": "r", "sealed": "AAAA"}
    )
    assert (await recv(tv.ws, "ErrorResultFrame"))["error"]["code"] == "invalid_format"
    assert await tv.code(cid=9) == "invalid_format"
    assert house.lock.calls == []
    # An id out of range is refused and does not block later ones.
    await tv.ws.send_json({**tv.frame(cid=10), "id": 2**64})
    assert (await recv(tv.ws, "ErrorResultFrame"))["error"]["code"] == "invalid_format"
    assert await tv.refusal(cid=10) is None
    assert state(hass).failures == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"door_id": ""},
        {"door_id": 3},
        {"ring_id": None},
        {"ring_id": "x" * 129},
        {"ring_id": "\ud800"},
        {"sealed": None},
        {"sealed": "A" * 104},
        {"sealed": "!" * 102 + "=="},
    ],
)
async def test_badly_formed_frames(hass, client, house, bad):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    await tv.ws.send_json({**tv.frame(), **bad})
    assert (await recv(tv.ws, "ErrorResultFrame"))["error"]["code"] == "invalid_format"
    assert house.lock.calls == []
    assert house.logbook[-1]["message"] == "Lounge TV was refused: the request could not be read"


async def test_role_claim_makes_no_difference(hass, client, house):
    tv = await link(hass, client, house.tv_b)
    await ring(hass)
    assert await tv.refusal(role="adult", allowed=True, admin_pin_fresh=True) == "not_allowed"
    assert house.lock.calls == []


async def test_seals_that_do_not_open_are_not_counted(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    other = await link(hass, client, house.tv_a)
    await ring(hass)
    ring_id = tv.ring_id()
    bad = [
        tv.seal(PIN, 99, ring_id),  # another command id
        other.seal(PIN, 2, ring_id),  # another connection
        tv.seal(PIN, 3, "another-ring"),
        tv.seal(PIN, 4, ring_id, "lock.other"),
        tv.seal(PIN, 5, ring_id, credential=b"\x01" * 32),
        tv.seal("", 6, ring_id, plain=b"12345".ljust(16, b"\0")),  # too short
        tv.seal("", 7, ring_id, plain=b"1234567890123".ljust(16, b"\0")),  # too long
        tv.seal("", 8, ring_id, plain=b"123456\x00123456".ljust(16, b"\0")),
        tv.seal("", 9, ring_id, plain=b"abcdefgh".ljust(16, b"\0")),
        tv.seal("", 10, ring_id, plain=b"\x0012345678".ljust(16, b"\0")),
    ]
    for sealed in bad:
        assert await tv.code(sealed=sealed) == "invalid_format", tv.cid
    assert state(hass).failures == 0
    assert house.lock.calls == []
    assert await tv.refusal() is None


# --- local only ---------------------------------------------------------------------


async def test_cloud_connection_gets_no_door_and_is_refused(hass, client, house):
    await _setup(hass, house, allow_cloud=True)
    with patch("custom_components.perch.access.is_cloud_connection", return_value=True):
        tv = await link(hass, client, house.tv_a)
        manifest = await tv.manifest()
        assert manifest["tv_id"] == "tv_a" and "doors" not in manifest
        await ring(hass)
        assert await tv.answer() == (False, "not_local", "unknown")
    assert house.lock.calls == []


async def test_origin_that_cannot_be_told_is_refused(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    with patch(
        "custom_components.perch.endpoint.request_origin", side_effect=RuntimeError("?")
    ):
        assert "doors" not in await tv.manifest()
        assert await tv.refusal() == "not_local"
    assert await tv.refusal() is None


# --- the ring -----------------------------------------------------------------------


async def test_ring_expiry_and_one_unlock_per_ring(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    hub = get_runtime(hass).hub
    now = dt_util.utcnow()
    hub.last_ring = Ring("old", now - timedelta(minutes=2, seconds=1))
    assert await tv.refusal() == "no_ring"
    hub.last_ring = Ring("future", now + timedelta(minutes=1))
    assert await tv.refusal() == "no_ring"
    hub.last_ring = Ring("live", now - timedelta(minutes=1, seconds=50))
    assert await tv.refusal(ring_id="made-up") == "no_ring"
    assert await tv.refusal() is None
    assert await tv.refusal() == "no_ring"
    assert len(house.lock.calls) == 1


async def test_restart_forgets_the_ring(hass, client, house):
    await ring(hass)
    ring_id = get_runtime(hass).hub.last_ring.id
    await reload(hass, house.entry)
    tv = await link(hass, client, house.tv_a)
    assert await tv.refusal(ring_id=ring_id) == "no_ring"
    assert house.lock.calls == []


async def test_two_tvs_racing_one_ring(hass, client, house):
    await _allow(hass, house, "tv_b")
    a = await link(hass, client, house.tv_a)
    b = await link(hass, client, house.tv_b)
    await ring(hass)
    house.lock.hold = asyncio.Event()
    first = asyncio.ensure_future(a.answer())
    second = asyncio.ensure_future(b.answer())
    await asyncio.sleep(0.5)
    assert not first.done() and not second.done()  # one at a time
    house.lock.hold.set()
    assert sorted([await first, await second], key=repr) == [
        (False, "no_ring", "unknown"),
        (True, None, "unlocked"),
    ]
    assert len(house.lock.calls) == 1


# --- the PIN and its lockouts -----------------------------------------------------


async def test_lockout_sequence_across_restarts_and_admin_re_enables(
    hass, client, house, hass_storage
):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal(WRONG) == "wrong_pin"
    await reload(hass, house.entry)
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.refusal(WRONG) == "locked_out"
    await hass.async_block_till_done()
    until = state(hass).locked_until - dt_util.utcnow().timestamp()
    assert 14 * 60 < until <= 15 * 60
    assert "locked for 15 minutes" in house.phone[-1]
    assert "doors" not in await tv.manifest()

    await reload(hass, house.entry)
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.refusal() == "locked_out"
    end_lockout(hass)
    assert "doors" in await tv.manifest()
    # A correct PIN resets the count, not the sequence.
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal() is None
    await ring(hass)
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal(WRONG) == "locked_out"
    await hass.async_block_till_done()
    until = state(hass).locked_until - dt_util.utcnow().timestamp()
    assert 59 * 60 < until <= 60 * 60
    assert "locked for 1 hour" in house.phone[-1]

    end_lockout(hass)
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal(WRONG) == "wrong_pin"
    assert await tv.refusal(WRONG) == "disabled"
    await hass.async_block_till_done()
    assert "now off" in house.phone[-1]
    assert hass_storage["perch.door"]["data"]["disabled"] is True
    await reload(hass, house.entry)
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.refusal() == "disabled"

    # The options form shows it off; switching it on is the re-enable.
    flow = await hass.config_entries.options.async_init(house.entry.entry_id)
    section = next(v for k, v in flow["data_schema"].schema.items() if k == "door")
    default = next(k for k in section.schema.schema if k == "door_enabled").default()
    assert default is False
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"advanced": {}, "doorbell": BELL,
         "door": {"door_enabled": True, "door_lock": LOCK}},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert state(hass).level == 0 and not state(hass).disabled
    await hass.async_block_till_done()
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.refusal() is None


async def test_wrong_pins_count_across_tvs(hass, client, house):
    await _allow(hass, house, "tv_b")
    a = await link(hass, client, house.tv_a)
    b = await link(hass, client, house.tv_b)
    await ring(hass)
    assert await a.refusal(WRONG) == "wrong_pin"
    assert await b.refusal(WRONG) == "wrong_pin"
    assert await a.refusal(WRONG) == "locked_out"


async def test_wrong_pin_is_saved_before_the_reply(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    store = get_runtime(hass).door._store
    real, release, saved = store.async_save, asyncio.Event(), []

    async def slow_save(data):
        saved.append(dict(data))
        await release.wait()
        await real(data)

    with patch.object(store, "async_save", slow_save):
        reply = asyncio.ensure_future(tv.refusal(WRONG))
        await asyncio.sleep(0.5)
        assert saved[0]["failures"] == 1
        assert not reply.done()
        release.set()
        assert await reply == "wrong_pin"


async def test_pin_turned_off(hass, client, house):
    await _setup(hass, house, door_pin_required=False, door_pin_hash=None)
    tv = await link(hass, client, house.tv_a)
    assert (await tv.manifest())["doors"][0]["pin_required"] is False
    for pin in ("", WRONG):  # a well-formed value is ignored
        await ring(hass)
        assert await tv.refusal(pin) is None
    await ring(hass)
    junk = tv.seal("", tv.cid + 1, tv.ring_id(), plain=b"abc".ljust(16, b"\0"))
    assert await tv.code(sealed=junk) == "invalid_format"
    assert len(house.lock.calls) == 2
    assert state(hass).failures == 0


async def test_pin_never_leaks(hass, client, house, caplog):
    caplog.set_level(logging.DEBUG)
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    for _ in range(3):
        await tv.refusal(WRONG)
    end_lockout(hass)
    await tv.refusal()
    await hass.async_block_till_done()
    text = caplog.text + repr(house.logbook) + repr(house.phone)
    for secret in (PIN, WRONG):
        assert secret not in text


# --- the lock's answer --------------------------------------------------------------


@pytest.mark.parametrize(
    ("then", "lock_state", "why"),
    [
        ("jammed", "jammed", "the lock is jammed"),
        ("unavailable", "unknown", "the lock became unavailable"),
        ("unlocking", "unknown", "the lock did not report unlocked in time"),
        ("open", "unknown", "the lock did not report unlocked in time"),
        (None, "locked", "the lock did not report unlocked in time"),
    ],
)
async def test_lock_that_does_not_report_unlocked(
    hass, client, house, then, lock_state, why
):
    house.lock.then = then
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    with patch("custom_components.perch.door.UNLOCK_WAIT", 0.2):
        assert await tv.answer() == (True, None, lock_state)
    await hass.async_block_till_done()
    assert why in house.logbook[-1]["message"]
    assert len(house.phone) == 1 and "Check the door" in house.phone[0]
    assert await tv.refusal() == "no_ring"  # used whatever happened


async def test_slow_lock_is_waited_for(hass, client, house):
    house.lock.then = "unlocking"
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    reply = asyncio.ensure_future(tv.answer())
    await asyncio.sleep(0.5)
    assert not reply.done()
    house.lock.set("unlocked")
    assert await reply == (True, None, "unlocked")


async def test_hung_service_call_times_out(hass, client, house):
    house.lock.hold = asyncio.Event()
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    with patch("custom_components.perch.door.UNLOCK_WAIT", 0.2):
        assert await tv.answer() == (True, None, "locked")
    house.lock.hold.set()


async def test_stale_unlocked_state_does_not_hide_a_failed_call(hass, client, house):
    house.lock.set("unlocked")
    house.lock.error = HomeAssistantError("offline")
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.code() == "unavailable"


async def test_failed_call_is_an_error_and_uses_the_ring(hass, client, house):
    house.lock.error = HomeAssistantError("offline")
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.code() == "unavailable"
    await hass.async_block_till_done()
    assert house.logbook[-1]["message"] == (
        "Lounge TV asked to unlock the door: the unlock call failed"
    )
    assert len(house.phone) == 1
    assert await tv.refusal() == "no_ring"


@pytest.mark.parametrize("lock_state", ["unavailable", None])
async def test_lock_unavailable_or_gone_keeps_the_ring(hass, client, house, lock_state):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    if lock_state:
        house.lock.set(lock_state)
    else:
        hass.states.async_remove(LOCK)
    assert await tv.answer() == (False, "door_unavailable", "unknown")
    assert house.lock.calls == [] and house.phone == []
    house.lock.set("locked")
    assert await tv.refusal() is None


async def test_another_door_id_is_unavailable(hass, client, house):
    hass.states.async_set("lock.other", "locked")
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.refusal(door_id="lock.other") == "door_unavailable"
    assert house.lock.calls == []


async def test_unlock_finishes_if_the_tv_goes_away(hass, house):
    """Home Assistant cancels the handler when a TV disconnects."""
    await ring(hass)
    house.lock.hold = asyncio.Event()
    tv = house.tv_a
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    server = X25519PrivateKey.generate()
    session = Session(server, b"c" * 32, tv.pub, tv.hash, local=True)
    ring_id = get_runtime(hass).hub.last_ring.id
    sealed = crypto.seal_unlock(
        PIN, server.public_key().public_bytes_raw(), tv.credential, b"c" * 32,
        tv.priv, 1, LOCK, ring_id,
    )
    frame = {
        "id": 1, "type": "perch/unlock", "door_id": LOCK, "ring_id": ring_id,
        "sealed": base64.b64encode(sealed).decode(),
    }
    handler = asyncio.ensure_future(
        run_command(hass, house.entry, "tv_a", frame, None, session)
    )
    while not house.lock.calls:
        await asyncio.sleep(0.01)
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    house.lock.hold.set()
    await hass.async_block_till_done()
    assert house.logbook[-1]["message"] == "Lounge TV unlocked the door"
    assert len(house.phone) == 1


# --- the manifest's door ------------------------------------------------------------


async def test_manifest_door_and_its_mac(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    (door,) = (await tv.manifest())["doors"]
    assert (door["id"], door["name"], door["pin_required"]) == (LOCK, "Front door", True)
    expected = crypto.door_mac(tv.key(DOOR_LABEL), LOCK, "Front door", True)
    assert base64.b64decode(door["mac"]) == expected
    other = await link(hass, client, house.tv_b)
    assert "doors" not in await other.manifest()


async def test_door_name_over_64_characters_is_not_used(hass, client, house):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    hass.states.async_set(LOCK, "locked", {"friendly_name": "é" * 64})
    assert (await tv.manifest())["doors"][0]["name"] == "é" * 64
    hass.states.async_set(LOCK, "locked", {"friendly_name": "é" * 65})
    assert "doors" not in await tv.manifest()
    assert await tv.refusal() == "disabled"
    assert house.lock.calls == []


# --- options ------------------------------------------------------------------------


async def _options(hass, entry, door, doorbell=BELL):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    user_input = {"advanced": {}, "door": door}
    if doorbell:
        user_input["doorbell"] = doorbell
    return await hass.config_entries.options.async_configure(flow["flow_id"], user_input)


def _pins(pin, confirm=None):
    return {"door_pin": pin, "door_pin_confirm": confirm or pin}


@pytest.mark.parametrize(
    ("door", "error"),
    [
        (_pins("123456", "123457"), "door_pin_mismatch"),
        ({"door_pin": "123456"}, "door_pin_mismatch"),
        (_pins("12345"), "door_pin_format"),
        (_pins("12345x"), "door_pin_format"),
        (_pins("1234567890123"), "door_pin_format"),
        ({"door_enabled": True, **_pins("123456")}, "door_needs_lock"),
        ({"door_enabled": True, "door_lock": LOCK}, "door_needs_pin"),
        ({"door_lock": "lock.coded"}, "door_lock_needs_code"),
        ({"door_enabled": True, "door_lock": "lock.coded", **_pins("123456")},
         "door_lock_needs_code"),
        ({"door_lock": "lock.wordy"}, "door_name_too_long"),
    ],
)
async def test_options_refuse_a_bad_setup(hass, world, door, error):
    hass.states.async_set("lock.coded", "locked", {"code_format": "^\\d{4}$"})
    hass.states.async_set("lock.wordy", "locked", {"friendly_name": "d" * 65})
    result = await _options(hass, world.entry, door)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert "door_lock" not in world.entry.options


async def test_options_need_a_doorbell(hass, world):
    result = await _options(
        hass, world.entry,
        {"door_enabled": True, "door_lock": LOCK, **_pins("123456")}, doorbell=None,
    )
    assert result["errors"] == {"base": "door_needs_doorbell"}


async def test_options_off_by_default_with_the_pin_on(hass, world):
    flow = await hass.config_entries.options.async_init(world.entry.entry_id)
    section = next(v for k, v in flow["data_schema"].schema.items() if k == "door")
    defaults = {str(k): k.default() for k in section.schema.schema if callable(k.default)}
    assert defaults == {"door_enabled": False, "door_pin_required": True}
    result = await _options(hass, world.entry, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert world.entry.options["door_enabled"] is False
    assert world.entry.options["door_pin_required"] is True
    assert "door_lock" not in world.entry.options
    assert not any(s.data.get("door_allowed") for s in world.entry.subentries.values())


async def test_options_store_only_a_hash_and_keep_it(hass, world):
    door = {"door_enabled": True, "door_lock": LOCK}
    result = await _options(hass, world.entry, {**door, **_pins("90817263")})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    options = world.entry.options
    assert "90817263" not in repr(options)
    assert "door_pin" not in options and "door_pin_confirm" not in options
    stored = options["door_pin_hash"]
    assert crypto.verify_pin("90817263", stored)
    await _options(hass, world.entry, door)
    assert world.entry.options["door_pin_hash"] == stored


async def test_options_without_a_pin(hass, world):
    result = await _options(
        hass, world.entry,
        {"door_enabled": True, "door_lock": LOCK, "door_pin_required": False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert world.entry.options["door_pin_required"] is False


async def test_options_choose_change_and_remove_the_lock(hass, world):
    """From a new entry. Removing needs unlocking off; the PIN is kept."""
    on = {"door_enabled": True, "door_lock": LOCK}
    await _options(hass, world.entry, {**on, **_pins("90817263")})
    pin_hash = world.entry.options["door_pin_hash"]
    await _options(hass, world.entry, {**on, "door_lock": "lock.back_door"})
    assert world.entry.options["door_lock"] == "lock.back_door"
    assert world.entry.options["door_pin_hash"] == pin_hash
    result = await _options(hass, world.entry, {"door_enabled": True})
    assert result["errors"] == {"base": "door_needs_lock"}
    result = await _options(hass, world.entry, {"door_enabled": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "door_lock" not in world.entry.options
    assert world.entry.options["door_enabled"] is False


async def test_stale_options_form_does_not_clear_a_lockout(hass, house):
    flow = await hass.config_entries.options.async_init(house.entry.entry_id)
    state(hass).level, state(hass).disabled = 3, True  # while the form is open
    await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"advanced": {}, "doorbell": BELL,
         "door": {"door_enabled": True, "door_lock": LOCK}},
    )
    assert state(hass).disabled is True


async def test_tv_allow_list_in_reconfigure(hass, world):
    sid = next(k for k, s in world.entry.subentries.items() if s.data["tv_id"] == "tv_b")
    flow = await world.entry.start_subentry_reconfigure_flow(hass, sid)
    room = world.entry.subentries[sid].data["room_id"]
    await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"room_id": room, "door_allowed": True}
    )
    assert world.entry.subentries[sid].data["door_allowed"] is True


async def test_re_enabling_tells_the_tvs(hass, client, house):
    """Even when saving leaves the options exactly as they were."""
    tv = await link(hass, client, house.tv_a)
    await tv.ws.send_json({"id": 1, "type": "perch/subscribe", "topics": ["manifest"]})
    await recv(tv.ws, "SubscribeResultFrame")
    tv.cid = 1
    state(hass).level, state(hass).disabled = 3, True
    assert "doors" not in await tv.manifest()
    await get_runtime(hass).door.async_reset()
    assert (await recv(tv.ws, "ManifestEventFrame"))["event"]["topic"] == "manifest"
    assert "doors" in await tv.manifest()


@pytest.mark.parametrize("change", ["tv_not_allowed", "switched_off"])
async def test_a_change_during_the_pin_check_stops_the_unlock(hass, client, house, change):
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    checking, release = threading.Event(), threading.Event()
    real = crypto.verify_pin

    def slow_verify(pin, stored):
        checking.set()
        release.wait(5)
        return real(pin, stored)

    with patch("custom_components.perch.door.crypto.verify_pin", slow_verify):
        reply = asyncio.ensure_future(tv.refusal())
        while not checking.is_set():
            await asyncio.sleep(0.01)
        # No block_till_done here: it would wait for the unlock itself.
        if change == "tv_not_allowed":
            sub = next(
                s for s in house.entry.subentries.values() if s.data["tv_id"] == "tv_a"
            )
            hass.config_entries.async_update_subentry(
                house.entry, sub, data={**sub.data, "door_allowed": False}
            )
        else:
            hass.config_entries.async_update_entry(
                house.entry, options={**house.entry.options, "door_enabled": False}
            )
        release.set()
        expected = "not_allowed" if change == "tv_not_allowed" else "disabled"
        assert await reply == expected
    assert house.lock.calls == []


async def test_unlocks_with_no_phone_picked(hass, client, house):
    await _setup(hass, house, notify_services=[])
    tv = await link(hass, client, house.tv_a)
    await ring(hass)
    assert await tv.answer() == (True, None, "unlocked")
    await hass.async_block_till_done()
    assert house.phone == []
    assert house.logbook[-1]["message"] == "Lounge TV unlocked the door"


@pytest.mark.parametrize(
    ("types", "fired", "opens"),
    [
        (["ring", "motion"], "motion", False),
        (["ring", "motion"], "ring", True),
        (["pressed"], "pressed", True),
    ],
)
async def test_event_doorbell_ring_types(hass, client, house, types, fired, opens):
    def fire(stamp, event_type):
        hass.states.async_set(
            "event.bell", stamp, {"event_types": types, "event_type": event_type}
        )

    fire("2026-01-01T00:00:00+00:00", None)
    await _setup(hass, house, doorbell="event.bell")
    tv = await link(hass, client, house.tv_a)
    tv.cid = 1
    await tv.ws.send_json({"id": 1, "type": "perch/subscribe", "topics": ["doorbell"]})
    await recv(tv.ws, "SubscribeResultFrame")
    fire("2026-01-01T00:00:01+00:00", fired)
    await hass.async_block_till_done()
    data = (await recv(tv.ws, "DoorbellEventFrame"))["event"]["data"]
    assert ("ring_id" in data) is opens
    assert await tv.refusal() == (None if opens else "no_ring")
    assert len(house.lock.calls) == int(opens)

