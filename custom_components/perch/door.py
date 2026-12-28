"""Unlocking the door: `perch/unlock`.

The companion's checks are the boundary, in the order of `protocol/README.md`
("Unlock"). A TV, however it was modified, can only ask; the one lock the admin
picked is unlocked only when every check passes. One request is handled at a time
across all TVs, one ring unlocks once, and a restart forgets the ring. Perch only
unlocks: it never locks, never opens a latch and never sends a lock code.

Wrong PINs are counted across all TVs and saved before the answer is sent: the
third in a row locks unlocking for 15 minutes, then 1 hour, then turns it off
until the admin turns it on again in options.

Every request, allowed or refused, is a logbook entry naming the TV, and every
unlock tells the admin's phones. The PIN is never logged, stored or returned.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import math
import re
from typing import Any, NamedTuple

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    CoreState,
    Event,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import crypto
from .const import (
    CONF_DOOR_ENABLED,
    CONF_DOOR_LOCK,
    CONF_DOOR_PIN_HASH,
    CONF_DOOR_PIN_REQUIRED,
    CONF_DOORBELL,
    DOMAIN,
    DOOR_LABEL,
    DOOR_LOCKOUTS,
    DOOR_NAME_MAX,
    DOOR_STORE_KEY,
    DOOR_TRIES,
    RING_WINDOW,
    UNLOCK_REPLY_LABEL,
    UNLOCK_SEALED_LEN,
    UNLOCK_WAIT,
)
from .scope import entity_name

_LOGGER = logging.getLogger(__name__)

EVENT_LOGBOOK_ENTRY = "logbook_entry"
NOTICE_ID = "perch_door_lockout"
_MARKUP = str.maketrans("", "", "[]()*_`<>#!|\r\n")
_LINK = re.compile(r"\S*(?:://|www\.)\S*", re.IGNORECASE)
_SEALED = re.compile(r"^[A-Za-z0-9+/]{102}==$")
_ID_MAX = 128

# What the logbook says after the TV's name, by outcome.
_WHY = {
    "unlocked": "unlocked the door",
    "locked": "asked to unlock the door: the lock did not report unlocked in time",
    "unknown": "asked to unlock the door: the lock did not report unlocked in time",
    "jammed": "asked to unlock the door: the lock is jammed",
    "unavailable": "asked to unlock the door: the lock became unavailable",
    "call_failed": "asked to unlock the door: the unlock call failed",
    "failed": "asked to unlock the door: the request failed",
    "not_local": "was refused: the request did not come over the home network",
    "disabled": "was refused: unlocking the door is off",
    "not_allowed": "was refused: this TV is not allowed to unlock the door",
    "locked_out": "was refused: unlocking is locked after wrong PINs",
    "no_ring": "was refused: no recent doorbell ring",
    "door_unavailable": "was refused: the door lock is not available",
    "lock_needs_code": "was refused: the lock needs a code",
    "wrong_pin": "was refused: wrong PIN",
    "invalid_format": "was refused: the request could not be read",
}
# What the phones are told after the lock was asked to unlock.
_PHONE = {
    "unlocked": "{name} unlocked the door from Perch.",
    "jammed": "{name} asked to unlock the door from Perch, but the lock is jammed. "
    "Check the door.",
}
_PHONE_UNSURE = (
    "{name} asked to unlock the door from Perch. The lock did not report unlocked. "
    "Check the door."
)


class Ring(NamedTuple):
    """One doorbell ring the companion saw itself."""

    id: str
    at: datetime


@dataclass
class Session:
    """What one authenticated connection needs for the door."""

    server: X25519PrivateKey
    challenge: bytes
    tv_pub: bytes
    stored_hash: str
    # True only when this connection, and the frame being answered, came over the
    # home network. Set for each frame; unknown counts as not.
    local: bool = False
    last_unlock_id: int = 0

    def key(self, label: bytes) -> bytes:
        """The door MAC or reply MAC key for this connection."""
        return crypto.session_key(
            label,
            self.server.exchange(X25519PublicKey.from_public_bytes(self.tv_pub)),
            bytes.fromhex(self.stored_hash),
            self.challenge,
            self.server.public_key().public_bytes_raw(),
            self.tv_pub,
        )


class UnlockError(Exception):
    """An error frame for `perch/unlock`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class _Request:
    command_id: int
    door_id: str
    ring_id: str
    sealed: bytes


@dataclass
class _State:
    failures: int = 0  # wrong PINs since the last lockout or success
    level: int = 0  # lockouts so far; reset only when the admin turns unlocking on
    locked_until: float | None = None  # UTC epoch seconds
    disabled: bool = False  # turned off by the last lockout step

    def as_dict(self) -> dict[str, Any]:
        return {
            "failures": self.failures,
            "level": self.level,
            "locked_until": self.locked_until,
            "disabled": self.disabled,
        }


def _plain(name: str) -> str:
    return " ".join(_LINK.sub(" ", name.translate(_MARKUP)).split()) or "A TV"


def lock_needs_code(hass: HomeAssistant, entity_id: str) -> bool:
    """True when the lock asks for a code of its own in Home Assistant."""
    state = hass.states.get(entity_id)
    return state is not None and state.attributes.get("code_format") is not None


def _lock_state(hass: HomeAssistant, entity_id: str) -> str:
    """The lock's state as the protocol names it, or `unavailable`."""
    state = hass.states.get(entity_id)
    if state is None or state.state == "unavailable":
        return "unavailable"
    return state.state if state.state in ("unlocked", "locked", "jammed") else "unknown"


def _text_id(value: Any) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= _ID_MAX:
        return None
    try:
        value.encode()
    except UnicodeEncodeError:
        return None
    return value


def _parse(command_id: int, frame: dict[str, Any]) -> _Request | None:
    door_id, ring_id = _text_id(frame.get("door_id")), _text_id(frame.get("ring_id"))
    sealed = frame.get("sealed")
    if door_id is None or ring_id is None or not isinstance(sealed, str):
        return None
    if not _SEALED.fullmatch(sealed):
        return None
    raw = base64.b64decode(sealed)
    if len(raw) != UNLOCK_SEALED_LEN:
        return None
    return _Request(command_id, door_id, ring_id, raw)


@dataclass
class Door:
    """The door for the loaded entry."""

    hass: HomeAssistant
    entry: ConfigEntry
    state: _State = field(default_factory=_State)
    _used_ring: str | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _lockout_timer: CALLBACK_TYPE | None = None
    _just_locked: bool = False
    _warned_name: bool = False

    def __post_init__(self) -> None:
        self._store: Store[dict[str, Any]] = Store(
            self.hass, 1, DOOR_STORE_KEY, atomic_writes=True
        )

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        until = data.get("locked_until")
        self.state = _State(
            failures=int(data.get("failures") or 0),
            level=int(data.get("level") or 0),
            locked_until=float(until)
            if isinstance(until, (int, float)) and math.isfinite(until)
            else None,
            disabled=bool(data.get("disabled", False)),
        )
        self._arm_lockout_end()

    @callback
    def async_unload(self) -> None:
        if self._lockout_timer:
            self._lockout_timer()
            self._lockout_timer = None

    # --- what the manifest and the options flow read ------------------------------

    def lock_id(self) -> str | None:
        return self.entry.options.get(CONF_DOOR_LOCK) or None

    def pin_required(self) -> bool:
        """Required unless the household turned it off."""
        return self.entry.options.get(CONF_DOOR_PIN_REQUIRED, True) is not False

    def name(self) -> str:
        return entity_name(self.hass, self.lock_id() or "")

    def set_up(self) -> bool:
        """The switch, a lock, a doorbell and, if asked for, a PIN are all set."""
        options = self.entry.options
        if not (
            options.get(CONF_DOOR_ENABLED)
            and self.lock_id()
            and options.get(CONF_DOORBELL)
            and (not self.pin_required() or options.get(CONF_DOOR_PIN_HASH))
        ):
            return False
        if len(self.name()) > DOOR_NAME_MAX:
            if not self._warned_name:
                self._warned_name = True
                _LOGGER.warning(
                    "Perch cannot offer the door: the lock's name is over %s characters",
                    DOOR_NAME_MAX,
                )
            return False
        return True

    def switched_on(self) -> bool:
        """What the options form shows: on in options and not turned off by a lockout."""
        return bool(self.entry.options.get(CONF_DOOR_ENABLED)) and not self.state.disabled

    def locked_out(self) -> bool:
        until = self.state.locked_until
        return until is not None and dt_util.utcnow().timestamp() < until

    def offered_to(self, tv_allowed: bool) -> bool:
        """This TV may unlock the door now."""
        return (
            self.set_up()
            and not self.state.disabled
            and tv_allowed
            and not self.locked_out()
        )

    async def async_reset(self) -> None:
        """The admin turned unlocking on again: forget every lockout."""
        self.state = _State()
        await self._store.async_save(self.state.as_dict())
        self._arm_lockout_end()
        persistent_notification.async_dismiss(self.hass, NOTICE_ID)
        # The saved options may be unchanged, so tell the TVs from here.
        self._manifest_changed()

    # --- the command ------------------------------------------------------------

    async def async_unlock(
        self,
        *,
        tv_name: str,
        tv_allowed: Callable[[], bool],
        session: Session | None,
        command_id: int,
        frame: dict[str, Any],
    ) -> dict[str, Any]:
        """Answer one `perch/unlock`. Returns the result; raises `UnlockError`
        for an error frame."""
        context = Context()
        request: _Request | None = None
        # Check 1. The id is recorded here, before anything can wait or refuse.
        if session is not None and session.last_unlock_id < command_id < 2**63:
            session.last_unlock_id = command_id
            request = _parse(command_id, frame)
        if session is None or request is None:
            self._log(tv_name, "invalid_format", context)
            raise UnlockError("invalid_format", "the unlock request could not be read")

        async with self._lock:
            outcome = "failed"
            called = False
            try:
                refusal = await self._decide(tv_allowed, session, request)
                if refusal is None:
                    called = True
                    outcome = await self._call_lock(request.door_id, context)
                    if outcome == "lock_needs_code":
                        # Nothing was unlocked: the ring is given back.
                        called, refusal = False, outcome
                        if self._used_ring == request.ring_id:
                            self._used_ring = None
                else:
                    outcome = refusal
            finally:
                self._log(tv_name, outcome, context)
                if called:
                    self._tell_phones(
                        _PHONE.get(outcome, _PHONE_UNSURE).format(name=_plain(tv_name))
                    )
            if self._just_locked:
                self._just_locked = False
                self._tell_lockout(tv_name)

        if outcome == "invalid_format":
            raise UnlockError("invalid_format", "sealed does not open")
        if outcome in ("call_failed", "unavailable_now"):
            raise UnlockError("unavailable", "the lock could not be unlocked")
        opened = refusal is None
        lock_state = (
            outcome if opened and outcome in ("unlocked", "locked", "jammed") else "unknown"
        )
        mac = crypto.reply_mac(
            session.key(UNLOCK_REPLY_LABEL),
            request.sealed,
            request.command_id,
            opened,
            refusal,
            lock_state,
        )
        return {
            "opened": opened,
            "refusal": refusal,
            "lock_state": lock_state,
            "mac": base64.b64encode(mac).decode(),
        }

    def _fresh_ring(self, ring_id: str) -> bool:
        """`ring_id` is the newest ring, under 2 minutes old and not used."""
        from .runtime import get_runtime  # noqa: PLC0415 - avoid an import cycle

        runtime = get_runtime(self.hass)
        ring = runtime.hub.last_ring if runtime and runtime.hub else None
        if ring is None or ring.id != ring_id or ring.id == self._used_ring:
            return False
        return timedelta(0) <= dt_util.utcnow() - ring.at <= RING_WINDOW

    def _refusal(
        self, tv_allowed: Callable[[], bool], session: Session, request: _Request
    ) -> str | None:
        """Checks 2 to 8: everything that does not need the seal."""
        if not session.local:
            return "not_local"
        if not self.set_up() or self.state.disabled:
            return "disabled"
        if not tv_allowed():
            return "not_allowed"
        if self.locked_out():
            return "locked_out"
        if not self._fresh_ring(request.ring_id):
            return "no_ring"
        lock = self.lock_id()
        if request.door_id != lock or _lock_state(self.hass, lock) == "unavailable":
            return "door_unavailable"
        if lock_needs_code(self.hass, lock):
            return "lock_needs_code"
        return None

    async def _decide(
        self, tv_allowed: Callable[[], bool], session: Session, request: _Request
    ) -> str | None:
        """None to unlock (the ring is then used up), else why not."""
        from .runtime import get_runtime  # noqa: PLC0415

        runtime = get_runtime(self.hass)
        if runtime is None or runtime.door is not self:
            return "unavailable_now"  # reloaded while this request waited
        if refusal := self._refusal(tv_allowed, session, request):
            return refusal
        pin = crypto.open_unlock(
            session.server,
            session.stored_hash,
            session.challenge,
            session.tv_pub,
            request.command_id,
            request.door_id,
            request.ring_id,
            request.sealed,
        )
        if pin is None:
            return "invalid_format"
        if self.pin_required():
            if not pin:
                return "invalid_format"
            if self.hass.state is CoreState.stopping:
                return "unavailable_now"  # a wrong PIN could not be saved now
            good = await self.hass.async_add_executor_job(
                crypto.verify_pin, pin, self.entry.options.get(CONF_DOOR_PIN_HASH)
            )
            if get_runtime(self.hass) is not runtime:
                return "unavailable_now"
            if not good:
                return await self._wrong_pin()
            # The check took time: look at everything again.
            if refusal := self._refusal(tv_allowed, session, request):
                return refusal
        del pin
        # Used up before the service is called, whatever happens next.
        self._used_ring = request.ring_id
        if self.pin_required() and self.state.failures:
            self.state.failures = 0
            await self._store.async_save(self.state.as_dict())
        return None

    async def _call_lock(self, lock: str, context: Context) -> str:
        """Call `lock.unlock` and wait up to 10 seconds for the lock to report.

        Returns `unlocked`, `locked`, `jammed`, `unknown`, `unavailable`,
        `call_failed` or `lock_needs_code`.
        """
        reported = asyncio.Event()

        @callback
        def _changed(event: Event) -> None:
            new, old = event.data["new_state"], event.data["old_state"]
            if new and new.state == "unlocked" and (old is None or old.state != "unlocked"):
                reported.set()

        unsub = async_track_state_change_event(self.hass, [lock], _changed)
        # A slow call is left running: cancelling it could stop a lock half way.
        call = self.hass.async_create_background_task(
            self.hass.services.async_call(
                "lock", "unlock", {"entity_id": lock}, blocking=True, context=context
            ),
            "perch unlock call",
        )
        call.add_done_callback(lambda task: task.cancelled() or task.exception())
        waiter = self.hass.async_create_background_task(reported.wait(), "perch unlock wait")
        try:
            loop = asyncio.get_running_loop()
            end = loop.time() + UNLOCK_WAIT
            pending: set[asyncio.Task[Any]] = {call, waiter}
            while pending and (left := end - loop.time()) > 0:
                done, pending = await asyncio.wait(
                    pending, timeout=left, return_when=asyncio.FIRST_COMPLETED
                )
                if reported.is_set():
                    return "unlocked"
                if call in done:
                    if call.cancelled() or call.exception() is not None:
                        break
                    if _lock_state(self.hass, lock) == "unlocked":
                        return "unlocked"
            if call.done():
                if call.cancelled():
                    return "call_failed"
                if (error := call.exception()) is not None:
                    if (
                        isinstance(error, ServiceValidationError)
                        and error.translation_domain == "lock"
                        and error.translation_key == "add_default_code"
                    ):
                        return "lock_needs_code"
                    _LOGGER.warning("Perch could not unlock the door")
                    return "call_failed"
            return _lock_state(self.hass, lock)
        finally:
            waiter.cancel()
            unsub()

    async def _wrong_pin(self) -> str:
        """Count a wrong PIN and save it before anything is answered."""
        state = self.state
        state.failures += 1
        if state.failures < DOOR_TRIES:
            await self._store.async_save(state.as_dict())
            return "wrong_pin"
        state.failures = 0
        state.level += 1
        if state.level > len(DOOR_LOCKOUTS):
            state.disabled = True
            state.locked_until = None
        else:
            span = DOOR_LOCKOUTS[state.level - 1]
            state.locked_until = (dt_util.utcnow() + span).timestamp()
        await self._store.async_save(state.as_dict())
        self._just_locked = True
        self._arm_lockout_end()
        self._manifest_changed()
        return "disabled" if state.disabled else "locked_out"

    # --- side effects -------------------------------------------------------------

    def _log(self, tv_name: str, outcome: str, context: Context) -> None:
        """A logbook entry naming the TV. Never the PIN."""
        self.hass.bus.async_fire(
            EVENT_LOGBOOK_ENTRY,
            {
                "name": "Perch",
                "message": f"{_plain(tv_name)} {_WHY.get(outcome, 'was refused')}",
                "domain": DOMAIN,
                "entity_id": self.lock_id(),
            },
            context=context,
        )

    def _tell_phones(self, message: str) -> None:
        """Send in the background: the answer to the TV never waits for a phone."""
        from .runtime import get_runtime  # noqa: PLC0415

        runtime = get_runtime(self.hass)
        if runtime is not None and runtime.notifier is not None:
            self.hass.async_create_background_task(
                runtime.notifier.async_admin_notice(message), "perch door notice"
            )

    def _tell_lockout(self, tv_name: str) -> None:
        name = _plain(tv_name)
        if self.state.disabled:
            message = (
                f"Wrong door PIN typed {DOOR_TRIES} times again on {name}. "
                "Unlocking the door from Perch is now off. Turn it on again in the "
                "Perch options in Home Assistant."
            )
        else:
            span = DOOR_LOCKOUTS[self.state.level - 1]
            minutes = int(span.total_seconds() // 60)
            wait = "1 hour" if minutes == 60 else f"{minutes} minutes"
            message = (
                f"Wrong door PIN typed {DOOR_TRIES} times on {name}. "
                f"Unlocking the door from Perch is locked for {wait}."
            )
        _LOGGER.warning("Perch door locked after wrong PINs (step %s)", self.state.level)
        persistent_notification.async_create(
            self.hass, message, title="Perch door PIN lockout", notification_id=NOTICE_ID
        )
        self._tell_phones(message)

    def _manifest_changed(self) -> None:
        from .runtime import get_runtime  # noqa: PLC0415

        runtime = get_runtime(self.hass)
        if runtime is not None and runtime.hub is not None:
            runtime.hub.entry_changed()

    def _arm_lockout_end(self) -> None:
        """When a timed lockout ends, tell the TVs to refetch the manifest."""
        if self._lockout_timer:
            self._lockout_timer()
            self._lockout_timer = None
        until = self.state.locked_until
        if until is None:
            return
        delay = until - dt_util.utcnow().timestamp()
        if delay <= 0:
            return

        @callback
        def _ended(_now: Any) -> None:
            self._lockout_timer = None
            self._manifest_changed()

        self._lockout_timer = async_call_later(self.hass, delay + 1, _ended)


def door_advert(hass: HomeAssistant, door: Door, session: Session) -> dict[str, Any]:
    """The manifest's door, with the MAC that binds it to this connection."""
    lock = door.lock_id()
    assert lock is not None
    name, pin_required = door.name(), door.pin_required()
    mac = crypto.door_mac(session.key(DOOR_LABEL), lock, name, pin_required)
    return {
        "id": lock,
        "name": name,
        "pin_required": pin_required,
        "mac": base64.b64encode(mac).decode(),
    }
