"""Data update coordinator for MrSteam iSteamX."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    MrSteamAuthError,
    MrSteamClient,
    MrSteamDevice,
    MrSteamError,
    decode_hex_minutes,
    decode_setpoint_f,
    format_app_steam_time,
    temp_wire_attempts,
)
from .const import (
    DEFAULT_SESSION_MINUTES,
    DOMAIN,
    KEY_APP_PROGRAM,
    MAX_SESSION_MINUTES,
    MAX_TARGET_F,
    MIN_SESSION_MINUTES,
    MIN_TARGET_F,
    R_PROGRAM_LIST,
    R_STEAM_ALERT,
    R_STEAM_H20,
    R_STEAM_STATUS,
    R_STEAM_TEMP,
    R_STEAM_TIME,
    STEAM_ON,
)

_LOGGER = logging.getLogger(__name__)

# After a command we must NOT immediately poll: a status read connects as
# thingName, which briefly kicks the device offline and would interrupt it
# processing the command. Give it an uninterrupted window, then confirm.
_POST_COMMAND_DELAY = 15
# Hardware (v0.1.7-gs1): time writes at ~23s and ~35s were ignored; writes at
# ~118s and ~6min stuck within 8-11s. A shadow read uses client_id=thingName
# and knocks the wall unit off AWS IoT, so scheduled polls must stay quiet
# while a command is settling. One status read at +25s, then no reads until
# the writes at +90s.
_START_SETTLE_S = 90
_STATUS_CHECK_S = 25
_QUIET_AFTER_WRITE_S = 15
_SECOND_LOOK_S = 10
_RETRY_GAP_S = 45
_MAX_ATTEMPTS = 3


def _whole_in_range(value: int | float, low: int, high: int, label: str) -> int:
    """Validate a user-entered session length."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HomeAssistantError(f"{label} must be a whole number")
    if isinstance(value, float) and not value.is_integer():
        raise HomeAssistantError(f"{label} must be a whole number")
    whole = int(value)
    if not low <= whole <= high:
        raise HomeAssistantError(f"{label} must be {low}-{high}")
    return whole


class MrSteamCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls one generator's shadow in short bursts and dispatches commands."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: MrSteamClient,
        device: MrSteamDevice,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {device.name}",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )
        self.client = client
        self.device = device
        self._session_minutes = DEFAULT_SESSION_MINUTES
        # None until the user (or a restored number) chooses a setpoint.
        # The number entity then shows reported deviceSteamTemp instead.
        self._target_f: int | None = None
        self._pending_unsub: Callable[[], None] | None = None
        self._command_gen = 0
        self._apply_token = 0
        self._followup: asyncio.Task[None] | None = None
        self._quiet_until = 0.0
        self._started_at: float | None = None
        self._last_shadow_read = 0.0

    async def async_shutdown(self) -> None:
        """Cancel a pending confirm before the coordinator stops."""
        self._cancel_followup()
        self._cancel_pending()
        await super().async_shutdown()

    def _stamp(self) -> str:
        """Wall-clock time plus seconds since the latest start command."""
        clock = datetime.now(timezone.utc).strftime("%H:%M:%S")
        if self._started_at is None:
            return clock
        return f"{clock} t+{time.monotonic() - self._started_at:.1f}s"

    def _within_start_settle(self) -> bool:
        if self._started_at is None:
            return False
        return time.monotonic() - self._started_at < _START_SETTLE_S

    def _mark_quiet(self, seconds: float) -> None:
        """Keep scheduled polls from connecting as thingName during this window."""
        until = time.monotonic() + seconds
        if until > self._quiet_until:
            self._quiet_until = until
        _LOGGER.info(
            "%s %s quiet %.0fs (coordinator polls return cache, no shadow read)",
            self._stamp(),
            self.device.name,
            seconds,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        if self.data is not None and time.monotonic() < self._quiet_until:
            left = self._quiet_until - time.monotonic()
            _LOGGER.info(
                "%s %s coordinator poll skipped; quiet for %.0fs more",
                self._stamp(),
                self.device.name,
                left,
            )
            return self.data
        _LOGGER.info("%s %s coordinator poll reading shadow", self._stamp(), self.device.name)
        try:
            doc = await self.hass.async_add_executor_job(
                self.client.get_shadow, self.device.thing_name
            )
        except MrSteamAuthError as err:
            # Triggers Home Assistant's reauth flow (ask for a new password).
            raise ConfigEntryAuthFailed(str(err)) from err
        except MrSteamError as err:
            raise UpdateFailed(str(err)) from err
        state = doc.get("state", {})
        reported = (state.get("reported") or {}).get("devices") or {}
        desired = (state.get("desired") or {}).get("steam") or {}
        self._last_shadow_read = time.monotonic()
        self._log_shadow("coordinator poll", reported)
        self._note_reported(reported)
        return {"reported": reported, "desired": desired, "version": doc.get("version")}

    def _log_diag_changes(self, reported: dict[str, Any]) -> None:
        """WARNING when generator water or the alert code changes.

        Neither field is documented as the auto-flush. pedantique exposes
        deviceSteamH20 as a bool for water in the generator tank and says the
        polarity (present vs low) is unconfirmed. deviceSteamAlert is only a
        raw hex string in the shadow; keepir and the pedantique sources do not
        define it. steamMaxTemp is a separate raw diagnostic already exposed.
        """
        if not self.data:
            return
        previous = self.reported
        old_water = previous.get(R_STEAM_H20)
        new_water = reported.get(R_STEAM_H20)
        if old_water != new_water:
            _LOGGER.warning(
                "%s %s deviceSteamH20 %r -> %r",
                self._stamp(),
                self.device.name,
                old_water,
                new_water,
            )
        old_alert = previous.get(R_STEAM_ALERT)
        new_alert = reported.get(R_STEAM_ALERT)
        if old_alert != new_alert:
            _LOGGER.warning(
                "%s %s deviceSteamAlert %r -> %r",
                self._stamp(),
                self.device.name,
                old_alert,
                new_alert,
            )

    def _note_reported(self, reported: dict[str, Any]) -> None:
        """Cancel deferred writes when a read shows steam off."""
        self._log_diag_changes(reported)
        status = reported.get(R_STEAM_STATUS)
        if status in (None, STEAM_ON):
            return
        if self._started_at is None and not self._followup_active():
            return
        _LOGGER.warning(
            "%s %s steam reported %s; cancelling deferred writes",
            self._stamp(),
            self.device.name,
            status,
        )
        self._started_at = None
        self._apply_token += 1
        task = self._followup
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
            self._followup = None

    def _log_shadow(self, why: str, reported: dict[str, Any]) -> None:
        _LOGGER.info(
            "%s %s read (%s) deviceSteamStatus=%s deviceSteamTime=%s deviceSteamTemp=%s",
            self._stamp(),
            self.device.name,
            why,
            reported.get(R_STEAM_STATUS),
            reported.get(R_STEAM_TIME),
            reported.get(R_STEAM_TEMP),
        )

    @property
    def reported(self) -> dict[str, Any]:
        return (self.data or {}).get("reported", {})

    @property
    def desired(self) -> dict[str, Any]:
        return (self.data or {}).get("desired", {})

    @property
    def programs(self) -> list[dict[str, Any]]:
        """Available program objects, e.g. {id, program_name, add_time, profiles_id}."""
        return [
            p
            for p in self.reported.get(R_PROGRAM_LIST, [])
            if isinstance(p, dict) and p.get("program_name")
        ]

    def program_by_name(self, name: str) -> dict[str, Any] | None:
        return next((p for p in self.programs if p.get("program_name") == name), None)

    @property
    def selected_program(self) -> dict[str, Any] | None:
        """The program object to start with.

        The device requires a FULL program object in desired.steam.appProgram
        (a bare "default" string is ignored). Prefer whatever the shadow's
        desired already holds; otherwise fall back to the first program.
        """
        cur = self.desired.get(KEY_APP_PROGRAM)
        if isinstance(cur, dict) and cur.get("program_name"):
            return cur
        return self.programs[0] if self.programs else None

    @property
    def current_program_name(self) -> str | None:
        cur = self.desired.get(KEY_APP_PROGRAM)
        if isinstance(cur, dict):
            return cur.get("program_name")
        sel = self.selected_program
        return sel.get("program_name") if sel else None

    # -- session length and setpoint -----------------------------------------
    @property
    def session_minutes(self) -> int:
        return self._session_minutes

    @property
    def target_temperature_f(self) -> int | None:
        """Chosen setpoint, or None to follow the program's reported value."""
        return self._target_f

    @property
    def reported_setpoint_f(self) -> float | None:
        return decode_setpoint_f(self.reported.get(R_STEAM_TEMP))

    @property
    def effective_target_f(self) -> float | None:
        if self._target_f is not None:
            return float(self._target_f)
        return self.reported_setpoint_f

    def restore_session_minutes(self, minutes: int | float) -> None:
        """Apply a restored length without notifying or writing the shadow."""
        self._session_minutes = _whole_in_range(
            minutes, MIN_SESSION_MINUTES, MAX_SESSION_MINUTES, "Session length"
        )

    def restore_target_temperature(self, temp_f: int | float) -> None:
        self._target_f = _whole_in_range(
            temp_f, MIN_TARGET_F, MAX_TARGET_F, "Target temperature"
        )

    async def async_set_session_minutes(self, minutes: int | float) -> None:
        self._session_minutes = _whole_in_range(
            minutes, MIN_SESSION_MINUTES, MAX_SESSION_MINUTES, "Session length"
        )
        self.async_update_listeners()
        self.request_live_update(force_temp=False)

    async def async_set_target_temperature(self, temp_f: int | float) -> None:
        self._target_f = _whole_in_range(
            temp_f, MIN_TARGET_F, MAX_TARGET_F, "Target temperature"
        )
        self.async_update_listeners()
        self.request_live_update(force_temp=True)

    def request_live_update(self, *, force_temp: bool = False) -> None:
        """Push minutes and/or setpoint, or fold the change into the start task.

        During the first 90s after start the background task has not written
        yet; it reads the latest values when that window ends. Later changes
        while steam is on use the same quiet write/confirm. Nothing is written
        while the generator is off.
        """
        if self._within_start_settle():
            _LOGGER.info(
                "%s %s change deferred until t+%ss (start settle)",
                self._stamp(),
                self.device.name,
                _START_SETTLE_S,
            )
            if not self._followup_active():
                self._spawn(self._after_start)
            return
        if self._followup_active():
            _LOGGER.info(
                "%s %s change kept for the in-flight session update",
                self._stamp(),
                self.device.name,
            )
            return
        if self.reported.get(R_STEAM_STATUS) != STEAM_ON:
            return
        self._spawn(
            lambda token: self._push_settings(
                token, do_minutes=not force_temp, do_temp=force_temp
            )
        )

    # -- commands ------------------------------------------------------------
    def _optimistic_status(self, status: str) -> None:
        """Reflect a command in the UI immediately (the real poll is delayed)."""
        data = dict(self.data or {})
        reported = dict(data.get("reported", {}))
        reported[R_STEAM_STATUS] = status
        data["reported"] = reported
        self.async_set_updated_data(data)

    def _store_desired_program(self, program: dict[str, Any]) -> None:
        """Show a program change before the delayed confirming read."""
        data = dict(self.data or {})
        desired = dict(data.get("desired") or {})
        desired[KEY_APP_PROGRAM] = program
        data["desired"] = desired
        self.async_set_updated_data(data)

    def _cancel_pending(self) -> None:
        unsub = self._pending_unsub
        self._pending_unsub = None
        if unsub is not None:
            unsub()

    def _call_later(self, action: Callable[..., Any]) -> None:
        """Run `action` after the post-command settle window.

        A newer start or stop cancels the previous callback, so a stop retry
        cannot fire after steam has been started again.
        """
        self._cancel_pending()
        self._pending_unsub = async_call_later(self.hass, _POST_COMMAND_DELAY, action)

    def _shutting_down(self) -> bool:
        return bool(getattr(self, "_shutdown_requested", False))

    async def _refresh_after_settle(self, _now) -> None:
        if self._shutting_down():
            return
        # Bypass the coordinator's refresh debounce so this read actually runs.
        await self.async_refresh()

    async def _send_command(self, func) -> None:
        """Run a blocking API command, surfacing failures to the user."""
        try:
            await self.hass.async_add_executor_job(func)
        except (MrSteamAuthError, MrSteamError) as err:
            raise HomeAssistantError(str(err)) from err

    def _schedule_stop_confirm(self, generation: int, *, retry: bool) -> None:
        async def _run(_now) -> None:
            await self._confirm_stop(generation, retry=retry)

        self._call_later(_run)

    async def _confirm_stop(self, generation: int, *, retry: bool) -> None:
        """Read the generator and, if it is still on, send stop one more time."""
        if generation != self._command_gen or self._shutting_down():
            return
        await self.async_refresh()
        if generation != self._command_gen or self._shutting_down():
            return
        if self.reported.get(R_STEAM_STATUS) != STEAM_ON:
            return
        if not retry:
            _LOGGER.warning(
                "%s still reported running after a stop retry", self.device.name
            )
            return
        _LOGGER.warning(
            "%s still reported running %ss after stop; sending stop again",
            self.device.name,
            _POST_COMMAND_DELAY,
        )
        try:
            await self._send_command(
                lambda: self.client.update_desired(
                    self.device.thing_name, steam_status=False
                )
            )
        except HomeAssistantError:
            _LOGGER.exception("Stop retry failed for %s", self.device.name)
            return
        if generation != self._command_gen or self._shutting_down():
            return
        self._schedule_stop_confirm(generation, retry=False)

    def _cancel_followup(self) -> None:
        self._apply_token += 1
        task = self._followup
        self._followup = None
        if task is not None and not task.done():
            task.cancel()

    def _followup_active(self) -> bool:
        return self._followup is not None and not self._followup.done()

    def _spawn(self, factory: Callable[[int], Any]) -> None:
        """Start a background apply. ``factory`` receives the new token."""
        self._cancel_followup()
        token = self._apply_token
        self._followup = self.hass.async_create_task(self._guard(factory(token)))

    async def _guard(self, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Session update failed for %s", self.device.name)

    def _token_ok(self, token: int) -> bool:
        return token == self._apply_token and not self._shutting_down()

    async def _read_shadow(self) -> dict[str, Any] | None:
        try:
            doc = await self.hass.async_add_executor_job(
                self.client.get_shadow, self.device.thing_name
            )
        except (MrSteamAuthError, MrSteamError) as err:
            _LOGGER.warning(
                "%s %s shadow read failed: %s", self._stamp(), self.device.name, err
            )
            return None
        state = doc.get("state", {}) if isinstance(doc, dict) else {}
        reported = (state.get("reported") or {}).get("devices") or {}
        desired = (state.get("desired") or {}).get("steam") or {}
        self._last_shadow_read = time.monotonic()
        self._log_shadow("explicit", reported)
        self._note_reported(reported)
        return {
            "reported": reported,
            "desired": desired,
            "version": doc.get("version") if isinstance(doc, dict) else None,
        }

    async def _wait_after_shadow_read(self, token: int) -> bool:
        """Do not publish while the wall unit is still reconnecting.

        A shadow read uses client_id=thingName and knocks the controller off
        AWS IoT. The session-time write at t+90s works because the previous
        read was ~65s earlier. A temperature write straight after the time
        confirm read does not.
        """
        if not self._last_shadow_read:
            return self._token_ok(token)
        wait = _QUIET_AFTER_WRITE_S - (time.monotonic() - self._last_shadow_read)
        if wait <= 0:
            return self._token_ok(token)
        _LOGGER.warning(
            "%s %s waiting %.0fs after the shadow read before the next write",
            self._stamp(),
            self.device.name,
            wait,
        )
        self._mark_quiet(wait)
        await asyncio.sleep(wait)
        return self._token_ok(token)

    def _abort_write_if_off(self, what: str) -> bool:
        """True when a deferred settings write must not be sent."""
        if self._shutting_down():
            return True
        status = self.reported.get(R_STEAM_STATUS)
        if status == STEAM_ON:
            return False
        _LOGGER.warning(
            "%s %s abort %s; steam is %s",
            self._stamp(),
            self.device.name,
            what,
            status,
        )
        self._started_at = None
        self._apply_token += 1
        return True

    async def _send_time(self, minutes: int) -> bool:
        if self._abort_write_if_off(f"appSteamTime {minutes} min"):
            return False
        _LOGGER.info(
            "%s %s write appSteamTime %s min (%s) without appSteamStatus",
            self._stamp(),
            self.device.name,
            minutes,
            format_app_steam_time(minutes),
        )
        try:
            await self._send_command(
                lambda m=minutes: self.client.update_desired(
                    self.device.thing_name, steam_time=m
                )
            )
        except HomeAssistantError:
            _LOGGER.exception(
                "%s %s write appSteamTime %s failed",
                self._stamp(),
                self.device.name,
                minutes,
            )
            return False
        return True

    async def _send_temp(self, temp_f: int, wire: int | str) -> bool:
        # WARNING so the exact payload shows in Home Assistant's default log.
        if self._abort_write_if_off(f"appSteamTemp {temp_f} F wire={wire!r}"):
            return False
        _LOGGER.warning(
            "%s %s write appSteamTemp %s F wire=%r without appSteamStatus",
            self._stamp(),
            self.device.name,
            temp_f,
            wire,
        )
        try:
            await self._send_command(
                lambda w=wire: self.client.update_desired(
                    self.device.thing_name,
                    steam_temp_wire=w,
                )
            )
        except HomeAssistantError:
            _LOGGER.exception(
                "%s %s write appSteamTemp %s F failed",
                self._stamp(),
                self.device.name,
                temp_f,
            )
            return False
        return True

    async def _look_twice(
        self,
        token: int,
        label: str,
        want: str,
        matches,
    ) -> bool:
        """One read after the quiet window, then one more 10s later if needed."""
        for look, pause in ((1, 0), (2, _SECOND_LOOK_S)):
            if pause:
                self._mark_quiet(pause)
                await asyncio.sleep(pause)
            if not self._token_ok(token):
                return False
            data = await self._read_shadow()
            if data is None:
                _LOGGER.info(
                    "%s %s result %s look %s read failed, want %s",
                    self._stamp(),
                    self.device.name,
                    label,
                    look,
                    want,
                )
                if look == 2:
                    return False
                continue
            self.async_set_updated_data(data)
            ok = matches(data["reported"])
            detail = (
                f"deviceSteamTime={data['reported'].get(R_STEAM_TIME)} "
                f"deviceSteamTemp={data['reported'].get(R_STEAM_TEMP)}"
            )
            if ok:
                _LOGGER.info(
                    "%s %s result %s look %s want %s -> match (%s)",
                    self._stamp(),
                    self.device.name,
                    label,
                    look,
                    want,
                    detail,
                )
                return True
            # WARNING is what Home Assistant shows at the default log level.
            _LOGGER.warning(
                "%s %s result %s look %s want %s -> mismatch (%s)",
                self._stamp(),
                self.device.name,
                label,
                look,
                want,
                detail,
            )
        return False

    async def _apply_minutes(self, minutes: int, token: int) -> None:
        """One write of the real length. A retry sends that same value again."""
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if not self._token_ok(token):
                return
            minutes = self._session_minutes
            if not await self._send_time(minutes):
                return
            self._mark_quiet(_QUIET_AFTER_WRITE_S)
            await asyncio.sleep(_QUIET_AFTER_WRITE_S)
            if not self._token_ok(token):
                return

            def _matches(reported: dict[str, Any], want: int = minutes) -> bool:
                return decode_hex_minutes(reported.get(R_STEAM_TIME)) == want

            if await self._look_twice(
                token, "deviceSteamTime", f"{minutes} min", _matches
            ):
                _LOGGER.info(
                    "%s %s summary session length %s min confirmed on attempt %s",
                    self._stamp(),
                    self.device.name,
                    minutes,
                    attempt,
                )
                return
            if attempt == _MAX_ATTEMPTS:
                _LOGGER.warning(
                    "%s %s session length was not confirmed at %s minutes after %s attempts",
                    self._stamp(),
                    self.device.name,
                    minutes,
                    _MAX_ATTEMPTS,
                )
                return
            _LOGGER.warning(
                "%s %s session length mismatch; resending %s min in %ss (attempt %s of %s)",
                self._stamp(),
                self.device.name,
                minutes,
                _RETRY_GAP_S,
                attempt + 1,
                _MAX_ATTEMPTS,
            )
            self._mark_quiet(_RETRY_GAP_S)
            await asyncio.sleep(_RETRY_GAP_S)

    async def _apply_temp(self, temp_f: int, token: int) -> None:
        """One write of the real setpoint, after the wall unit has reconnected."""
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if not self._token_ok(token):
                return
            if self._target_f is None:
                return
            temp_f = self._target_f
            if self._setpoint_matches(temp_f):
                _LOGGER.info(
                    "%s %s skip appSteamTemp; reported setpoint already %s F",
                    self._stamp(),
                    self.device.name,
                    temp_f,
                )
                return
            if not await self._wait_after_shadow_read(token):
                return
            reported = self.reported.get(R_STEAM_TEMP)
            forms = temp_wire_attempts(temp_f, reported)
            wire = forms[min(attempt - 1, len(forms) - 1)]
            if not await self._send_temp(temp_f, wire):
                return
            self._mark_quiet(_QUIET_AFTER_WRITE_S)
            await asyncio.sleep(_QUIET_AFTER_WRITE_S)
            if not self._token_ok(token):
                return

            def _matches(reported: dict[str, Any], want: int = temp_f) -> bool:
                got = decode_setpoint_f(reported.get(R_STEAM_TEMP))
                return got is not None and int(round(got)) == want

            if await self._look_twice(
                token, "deviceSteamTemp", f"{temp_f} F", _matches
            ):
                _LOGGER.info(
                    "%s %s summary target %s F confirmed on attempt %s",
                    self._stamp(),
                    self.device.name,
                    temp_f,
                    attempt,
                )
                return
            if attempt == _MAX_ATTEMPTS:
                _LOGGER.warning(
                    "%s %s target was not confirmed at %s F after %s attempts "
                    "(deviceSteamTemp=%s)",
                    self._stamp(),
                    self.device.name,
                    temp_f,
                    _MAX_ATTEMPTS,
                    self.reported.get(R_STEAM_TEMP),
                )
                return
            _LOGGER.warning(
                "%s %s target mismatch; resending %s F in %ss (attempt %s of %s)",
                self._stamp(),
                self.device.name,
                temp_f,
                _RETRY_GAP_S,
                attempt + 1,
                _MAX_ATTEMPTS,
            )
            self._mark_quiet(_RETRY_GAP_S)
            await asyncio.sleep(_RETRY_GAP_S)

    def _setpoint_matches(self, temp_f: int) -> bool:
        got = self.reported_setpoint_f
        return got is not None and int(round(got)) == temp_f

    async def _push_settings(
        self, token: int, *, do_minutes: bool, do_temp: bool
    ) -> None:
        """Apply session length and/or setpoint. Re-reads if they change mid-send."""
        for _ in range(4):
            if not self._token_ok(token):
                return
            minutes = self._session_minutes
            target = self._target_f
            if do_minutes:
                await self._apply_minutes(minutes, token)
            # A saved setpoint that already matches the generator is left alone
            # so a start does not bump the temperature by a degree and back.
            # An explicit change while steaming is sent even so.
            send_temp = target is not None and (
                do_temp or not self._setpoint_matches(target)
            )
            if send_temp and self._token_ok(token):
                await self._apply_temp(target, token)
            if not self._token_ok(token):
                return
            if self._session_minutes != minutes:
                do_minutes = True
            if self._target_f != target:
                do_temp = True
            if self._session_minutes == minutes and self._target_f == target:
                return
        _LOGGER.warning(
            "%s session settings kept changing; stopped reapplying", self.device.name
        )

    async def _after_start(self, token: int) -> None:
        """One status read at +25s, then session writes at +90s."""
        started = self._started_at
        if started is None:
            return
        delay = _STATUS_CHECK_S - (time.monotonic() - started)
        if delay > 0:
            await asyncio.sleep(delay)
        if not self._token_ok(token):
            return
        data = await self._read_shadow()
        if not self._token_ok(token):
            # A reported-off reading already cancelled the deferred writes.
            return
        if data is None:
            _LOGGER.warning(
                "%s %s status check at t+%ss failed; session writes still wait until t+%ss",
                self._stamp(),
                self.device.name,
                _STATUS_CHECK_S,
                _START_SETTLE_S,
            )
        else:
            self.async_set_updated_data(data)
            status = data["reported"].get(R_STEAM_STATUS)
            _LOGGER.info(
                "%s %s status check deviceSteamStatus=%s",
                self._stamp(),
                self.device.name,
                status,
            )
            if status != STEAM_ON:
                return
        remain = (started + _START_SETTLE_S) - time.monotonic()
        if remain > 0:
            _LOGGER.info(
                "%s %s waiting %.0fs more before session writes (t+%ss)",
                self._stamp(),
                self.device.name,
                remain,
                _START_SETTLE_S,
            )
            await asyncio.sleep(remain)
        if not self._token_ok(token):
            return
        await self._push_settings(token, do_minutes=True, do_temp=False)

    async def async_set_steam(self, on: bool) -> None:
        """Start or stop steam (command via a unique app-*-dev client)."""
        if on:
            program = self.selected_program
            if program is None:
                raise HomeAssistantError(
                    "No steam programs available to start; create one in the app first"
                )
            self._command_gen += 1
            self._cancel_pending()
            self._cancel_followup()
            self._started_at = time.monotonic()
            self._mark_quiet(_START_SETTLE_S)
            _LOGGER.info(
                "%s %s write appSteamStatus=true appProgram=%s (no appSteamTime yet; quiet %ss)",
                self._stamp(),
                self.device.name,
                program.get("program_name"),
                _START_SETTLE_S,
            )
            await self._send_command(
                lambda p=program: self.client.update_desired(
                    self.device.thing_name, steam_status=True, program=p
                )
            )
            # The service returns here. Length and setpoint are applied in the
            # background after the generator actually reports steaming.
            # Optimistic OFF is intentionally not done on stop: a local off the
            # generator ignored made the switch flip off and back on.
            self._store_desired_program(program)
            self._optimistic_status(STEAM_ON)
            self._spawn(self._after_start)
            return

        self._command_gen += 1
        generation = self._command_gen
        self._cancel_pending()
        self._cancel_followup()
        # Let the stop confirm read. A quiet window left over from start would
        # hide a generator that ignored the stop.
        _LOGGER.info(
            "%s %s write appSteamStatus=false", self._stamp(), self.device.name
        )
        self._quiet_until = time.monotonic()
        self._started_at = None
        await self._send_command(
            lambda: self.client.update_desired(
                self.device.thing_name, steam_status=False
            )
        )
        self._schedule_stop_confirm(generation, retry=True)

    async def async_set_program(self, name: str) -> None:
        program = self.program_by_name(name)
        if program is None:
            raise HomeAssistantError(f"Unknown program: {name}")
        await self._send_command(
            lambda p=program: self.client.update_desired(
                self.device.thing_name, program=p
            )
        )
        self._store_desired_program(program)
        # Don't cancel a stop confirm: choosing a program is not a new
        # start/stop, and that confirm is what retries a stop the generator
        # ignored. If one is already waiting, its refresh is enough.
        if self._pending_unsub is None:
            self._call_later(self._refresh_after_settle)
