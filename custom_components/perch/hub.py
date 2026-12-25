"""Pushes to subscribed sockets: doorbell, states and manifest.

Subscriptions live per socket and die with it. Every push is resolved from the
TV bound to the socket, so a TV only ever hears about its own scope.

Light changes are gathered for STATE_PUSH_DELAY seconds and sent as one push.
A TV's scope is cached for pushes only (commands always build it afresh) and
dropped when the entry or the entity, device or area registry changes.
"""

from __future__ import annotations

from datetime import datetime
import logging
import secrets
from typing import Any

from aiohttp import web

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from .commands import TOPICS, light_state
from .const import CONF_DOORBELL, STATE_PUSH_DELAY
from .door import Ring
from .scope import TvScope, build_scope

_LOGGER = logging.getLogger(__name__)
_IGNORED = ("unavailable", "unknown")


@callback
def _is_light(data: Any) -> bool:
    return data["entity_id"].startswith("light.")


class PushHub:
    """Subscriptions and the pushes that feed them."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.last_ring: Ring | None = None
        # socket -> (tv_id, {topic: id of the newest subscribe command})
        self._subs: dict[web.WebSocketResponse, tuple[str, dict[str, int]]] = {}
        self._doorbell: str | None = None
        self._unsub_doorbell = None
        self._unsub_lights = None
        self._unsub_registries: list[CALLBACK_TYPE] = []
        self._scopes: dict[str, TvScope | None] = {}
        self._changed: set[str] = set()  # lights waiting for the next push
        self._cancel_flush: CALLBACK_TYPE | None = None

    @callback
    def async_start(self) -> None:
        self._unsub_lights = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED,
            self._light_changed,
            event_filter=_is_light,
        )
        self._unsub_registries = [
            self.hass.bus.async_listen(event_type, self._registry_changed)
            for event_type in (
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                dr.EVENT_DEVICE_REGISTRY_UPDATED,
                ar.EVENT_AREA_REGISTRY_UPDATED,
            )
        ]
        self.rearm()

    @callback
    def async_stop(self) -> None:
        if self._unsub_lights:
            self._unsub_lights()
            self._unsub_lights = None
        for unsub in self._unsub_registries:
            unsub()
        self._unsub_registries = []
        if self._cancel_flush:
            self._cancel_flush()
            self._cancel_flush = None
        self._changed.clear()
        self._scopes.clear()
        self._disarm()
        self._subs.clear()

    def _disarm(self) -> None:
        if self._unsub_doorbell:
            self._unsub_doorbell()
            self._unsub_doorbell = None
        self._doorbell = None
        self.last_ring = None  # a ring counts only for the doorbell it came from

    @callback
    def rearm(self) -> None:
        """Watch the current doorbell option entity (options may have changed)."""
        wanted = self.entry.options.get(CONF_DOORBELL) or None
        if wanted == self._doorbell and (self._unsub_doorbell or not wanted):
            return
        self._disarm()
        if wanted:
            self._doorbell = wanted
            self._unsub_doorbell = async_track_state_change_event(
                self.hass, [wanted], self._doorbell_changed
            )

    @callback
    def entry_changed(self) -> None:
        """Options or subentries changed: re-arm and tell every subscriber."""
        self._scopes.clear()
        self.rearm()
        self._push_all("manifest", lambda tv_id: {})

    @callback
    def _registry_changed(self, event: Event) -> None:
        self._scopes.clear()

    def _scope(self, tv_id: str) -> TvScope | None:
        if tv_id not in self._scopes:
            self._scopes[tv_id] = build_scope(self.hass, self.entry, tv_id)
        return self._scopes[tv_id]

    @callback
    def subscribe(
        self, ws: web.WebSocketResponse, tv_id: str, topics: list[str], cid: int
    ) -> list[str]:
        _, mine = self._subs.setdefault(ws, (tv_id, {}))
        for topic in topics:
            mine[topic] = cid
        return sorted(mine)

    @callback
    def drop(self, ws: web.WebSocketResponse) -> None:
        self._subs.pop(ws, None)

    @callback
    def _doorbell_changed(self, event: Event) -> None:
        new, old = event.data["new_state"], event.data["old_state"]
        if new is None or old is None:
            return
        if new.state in _IGNORED or old.state in _IGNORED:
            return
        if new.entity_id.startswith("event."):
            pressed = new.state != old.state
        else:
            pressed = old.state == "off" and new.state == "on"
        if not pressed:
            return
        now = dt_util.utcnow()
        # An event entity that names "ring" opens the unlock window only for that
        # type. Its other events still show the doorbell, with no `ring_id`.
        ring = None
        if not (
            new.entity_id.startswith("event.")
            and "ring" in (new.attributes.get("event_types") or ())
            and new.attributes.get("event_type") != "ring"
        ):
            # 128 random bits: never reused, not even after a restart.
            ring = self.last_ring = Ring(secrets.token_hex(16), now)
        rang_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        entity_id = new.entity_id

        def data(tv_id: str) -> dict[str, Any] | None:
            scope = self._scope(tv_id)
            if scope is None or scope.doorbell != entity_id:
                return None
            out = {"camera_id": scope.doorbell_camera, "rang_at": rang_at}
            if ring is not None:
                out["ring_id"] = ring.id
            return out

        self._push_all("doorbell", data)

    @callback
    def _light_changed(self, event: Event) -> None:
        self._changed.add(event.data["entity_id"])
        # Not restarted by later changes, so a busy light cannot hold the push back.
        if self._cancel_flush is None:
            self._cancel_flush = async_call_later(
                self.hass, STATE_PUSH_DELAY, self._flush_lights
            )

    @callback
    def _flush_lights(self, _now: datetime) -> None:
        self._cancel_flush = None
        changed, self._changed = self._changed, set()

        def data(tv_id: str) -> dict[str, Any] | None:
            scope = self._scope(tv_id)
            if scope is None or not (mine := changed & scope.lights):
                return None
            return {"lights": [light_state(self.hass, e) for e in sorted(mine)]}

        self._push_all("states", data)

    # `events` is accepted but never pushed: the app reads
    # `perch/events` on demand, so a push is not needed.

    def _push_all(self, topic: str, data_for) -> None:
        for ws, (tv_id, topics) in list(self._subs.items()):
            cid = topics.get(topic)
            if cid is None:
                continue
            data = data_for(tv_id)
            if data is None:
                continue
            frame = {"id": cid, "type": "event", "event": {"topic": topic, "data": data}}
            self.hass.async_create_background_task(
                self._send(ws, frame), f"perch push {topic}"
            )

    async def _send(self, ws: web.WebSocketResponse, frame: dict[str, Any]) -> None:
        if ws.closed:
            return
        try:
            await ws.send_json(frame)
        except (ConnectionError, RuntimeError):
            _LOGGER.debug("Push to a closing socket dropped")
