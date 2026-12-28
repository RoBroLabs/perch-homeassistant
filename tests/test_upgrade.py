"""Upgrade from 0.1.2 and downgrade back to it, using the real 0.1.2 code.

Each `_running` block is one Home Assistant start: a new instance that reads what
the one before it saved, with the Perch code of the chosen version. The old code
comes from the `0.1.2` git tag; without the tag these tests are skipped.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import io
from pathlib import Path
import subprocess
import sys
import tarfile
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import async_test_home_assistant

from homeassistant import loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

import custom_components

from .test_endpoint import Tv, cmd, connect

OLD = "0.1.2"
ROOT = Path(__file__).parent.parent
LOCK = "lock.front_door"
OTHER_LOCK = "lock.back_door"
PIN = "13572468"


@pytest.fixture
def old_code(tmp_path) -> str:
    """The `custom_components` folder as released in 0.1.2."""
    try:
        archive = subprocess.run(
            ["git", "archive", f"refs/tags/{OLD}", "custom_components/perch"],
            cwd=ROOT,
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"the {OLD} git tag is not available")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tmp_path, filter="data")
    return str(tmp_path / "custom_components")


def _forget_perch() -> dict:
    """Drop the imported Perch modules, as a restart does."""
    names = [n for n in sys.modules if n.startswith("custom_components.perch")]
    return {n: sys.modules.pop(n) for n in names}


class _Client:
    """A web client made at first use: making one freezes the router, so Perch
    must have registered its views by then."""

    def __init__(self, hass, factory) -> None:
        self._hass, self._factory, self._client = hass, factory, None

    async def ws_connect(self, path):
        if self._client is None:
            self._client = await self._factory(self._hass.http.app)
        return await self._client.ws_connect(path)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()


@asynccontextmanager
async def _running(code: str | None, aiohttp_client):
    """Start Home Assistant with `code` (None: this checkout), then stop it."""
    saved = _forget_perch()
    path = custom_components.__path__
    if code:
        custom_components.__path__ = [code]
    try:
        async with async_test_home_assistant() as hass:
            hass.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)
            assert await async_setup_component(hass, "http", {})
            await hass.config_entries.async_initialize()
            _house(hass)
            for entry in hass.config_entries.async_entries("perch"):
                assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            with patch("custom_components.perch.endpoint.HEARTBEAT", None, create=True):
                client = _Client(hass, aiohttp_client)
                try:
                    yield hass, client
                finally:
                    await client.close()
                    await hass.async_stop(force=True)
    finally:
        _forget_perch()
        sys.modules.update(saved)
        custom_components.__path__ = path


def _house(hass) -> None:
    """What the household has: a room, a camera, a bell, a scene and two locks."""
    ar.async_get(hass).async_get_or_create("Lounge")
    registry = er.async_get(hass)
    registry.async_get_or_create("camera", "test", "front", suggested_object_id="front")
    hass.states.async_set("camera.front", "idle", {"access_token": "tok"})
    hass.states.async_set("binary_sensor.bell", "off")
    hass.states.async_set("scene.movie_night", "scening")
    hass.states.async_set(LOCK, "locked", {"friendly_name": "Front door"})
    hass.states.async_set(OTHER_LOCK, "locked", {"friendly_name": "Back door"})


def _entry(hass):
    (entry,) = hass.config_entries.async_entries("perch")
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _saved(entry):
    """What Home Assistant keeps for Perch."""
    return (
        dict(entry.data),
        dict(entry.options),
        {k: (s.title, s.unique_id, dict(s.data)) for k, s in entry.subentries.items()},
    )


async def _add_perch_as_old(hass, tv: Tv, room: str) -> None:
    """Add Perch, pair a TV, give it a room and pick options, through 0.1.2's
    own flows."""
    from custom_components.perch import crypto  # the 0.1.2 module

    flow = await hass.config_entries.flow.async_init("perch", context={"source": "user"})
    await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    entry = _entry(hass)

    runtime = hass.data["perch"]
    nonce = bytes(16)
    window_mac = crypto.binding_hmac("482916", tv.pub, nonce)
    runtime.pairing.start(tv.name, tv.pub, nonce, window_mac, source="10.1.0.1")
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tv"), context={"source": "user"}
    )
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"code": "482916"}
    )
    # Keep the credential the TV would have opened from the envelope.
    with patch.object(crypto, "new_credential", return_value=tv.credential):
        await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "match"}
        )
    await hass.async_block_till_done()
    ((sid, sub),) = entry.subentries.items()
    tv.tv_id = sub.data["tv_id"]
    flow = await _reconfigure(hass, entry, sid)
    await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"room_id": room}
    )
    await _options(hass, entry, {
        "cameras": ["camera.front"],
        "doorbell": "binary_sensor.bell",
        "scenes": ["scene.movie_night"],
        "restore_timeout": 25,
        "advanced": {"pairing_attempts": 7, "allow_cloud": True},
    }, {"doorbell_camera": "camera.front", "movie_night_scene": "scene.movie_night"})


async def _reconfigure(hass, entry, sid):
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tv"),
        context={"source": "reconfigure", "subentry_id": sid},
    )


async def _options(hass, entry, first, second=None):
    """Both pages of Configure; returns the last result."""
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"], first)
    if result.get("step_id") == "details":
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], second or {}
        )
    await hass.async_block_till_done()
    return result


def _page_one(entry, door):
    """Page one with what is already chosen kept, as the form pre-fills it."""
    old = entry.options
    return {
        "cameras": old["cameras"],
        "doorbell": old["doorbell"],
        "scenes": old["scenes"],
        "restore_timeout": old["restore_timeout"],
        "advanced": {},
        "door": door,
    }


def _page_two(entry):
    return {k: entry.options[k] for k in ("doorbell_camera", "movie_night_scene")}


async def _door(hass, entry, door):
    return await _options(hass, entry, _page_one(entry, door), _page_two(entry))


async def _manifest(client, tv):
    ws = await connect(client, tv)
    data = await cmd(ws, 1, "perch/manifest")
    await ws.close()
    return data["result"]


async def _install_old(old_code, aiohttp_client):
    tv = Tv("unset", "Lounge TV", "")
    async with _running(old_code, aiohttp_client) as (hass, client):
        room = ar.async_get(hass).async_get_or_create("Lounge").id
        await _add_perch_as_old(hass, tv, room)
        saved = _saved(_entry(hass))
        manifest = await _manifest(client, tv)
    return tv, saved, manifest


async def test_upgrade_keeps_pairing_rooms_and_options(
    hass_storage, old_code, aiohttp_client, socket_enabled
):
    tv, saved, before = await _install_old(old_code, aiohttp_client)

    async with _running(None, aiohttp_client) as (hass, client):
        entry = _entry(hass)
        assert _saved(entry) == saved
        after = await _manifest(client, tv)  # the old credential still works
        for key in ("rooms", "cameras", "scenes"):
            assert before[key]
            assert after.get(key) == before.get(key)
        assert "doors" not in after

        # Choose a lock from the upgraded entry.
        result = await _door(hass, entry, {
            "door_enabled": True, "door_lock": LOCK,
            "door_pin": PIN, "door_pin_confirm": PIN,
        })
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["door_lock"] == LOCK
        assert {k: entry.options[k] for k in saved[1]} == saved[1]

        # Change it; the PIN is kept.
        pin_hash = entry.options["door_pin_hash"]
        await _door(hass, entry, {"door_enabled": True, "door_lock": OTHER_LOCK})
        assert entry.options["door_lock"] == OTHER_LOCK
        assert entry.options["door_pin_hash"] == pin_hash

        # It cannot be removed while unlocking is on.
        result = await _door(hass, entry, {"door_enabled": True})
        assert result["errors"] == {"base": "door_needs_lock"}
        assert entry.options["door_lock"] == OTHER_LOCK

        await _door(hass, entry, {"door_enabled": False})
        assert "door_lock" not in entry.options
        assert entry.options["door_enabled"] is False
        assert _saved(entry)[2] == saved[2]  # pairing and rooms untouched


async def test_downgrade_with_a_door_lock_chosen(
    hass_storage, old_code, aiohttp_client, socket_enabled
):
    tv, _, _ = await _install_old(old_code, aiohttp_client)
    async with _running(None, aiohttp_client) as (hass, client):
        entry = _entry(hass)
        await _door(hass, entry, {
            "door_enabled": True, "door_lock": LOCK,
            "door_pin": PIN, "door_pin_confirm": PIN,
        })
        ((sid, sub),) = entry.subentries.items()
        flow = await _reconfigure(hass, entry, sid)
        await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"room_id": sub.data["room_id"], "door_allowed": True}
        )
        await hass.async_block_till_done()
        new = _saved(entry)

    async with _running(old_code, aiohttp_client) as (hass, client):
        entry = _entry(hass)  # loads
        assert _saved(entry) == new  # and leaves the door settings alone
        manifest = await _manifest(client, tv)  # still paired
        assert "doors" not in manifest
        ws = await connect(client, tv)
        answer = await cmd(ws, 1, "perch/unlock")
        assert answer["error"]["code"] == "unknown_command"
        await ws.close()
        # Saving Configure in 0.1.2 writes only the options it knows.
        await _options(hass, entry, {
            k: entry.options[k] for k in ("cameras", "doorbell", "scenes")
        } | {"advanced": {}}, _page_two(entry))
        assert not [k for k in entry.options if k.startswith(("door_", "notify_"))]
        assert [s.data["door_allowed"] for s in entry.subentries.values()] == [True]

    async with _running(None, aiohttp_client) as (hass, client):
        entry = _entry(hass)
        assert "door_lock" not in entry.options  # the lock must be chosen again
        assert "doors" not in await _manifest(client, tv)
