"""Data update coordinator for MrSteam iSteamX."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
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
# The generator ignores appSteamTime / appSteamTemp until it is actually
# steaming, and it only acts on a shadow value that changes. Poll until on,
# then write a neighbor value and the real value.
_STEAM_ON_POLL_S = 2
_STEAM_ON_TIMEOUT_S = 30
_NUDGE_GAP_S = 1.5
_CONFIRM_POLL_S = 2
_CONFIRM_TIMEOUT_S = 8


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


def _neighbor(value: int, low: int, high: int) -> int:
    """A different in-range value so the controller sees a shadow change."""
    if value < high:
        return value + 1
    return value - 1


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
        self._waiting_for_on = False

    async def async_shutdown(self) -> None:
        """Cancel a pending confirm before the coordinator stops."""
        self._cancel_followup()
        self._cancel_pending()
        await super().async_shutdown()

    async def _async_update_data(self) -> dict[str, Any]:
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
        return {"reported": reported, "desired": desired, "version": doc.get("version")}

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
        """Push minutes and, when needed, the setpoint if steam is already on.

        A start that is still waiting for the generator keeps the new values
        and applies them when steam reports on. Nothing is written while the
        generator is off: a steam block is only accepted during a session, and
        one without ``appSteamStatus: true`` is treated as off.
        """
        if self._followup_active():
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
        self._waiting_for_on = False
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
            _LOGGER.debug("Shadow read failed for %s: %s", self.device.name, err)
            return None
        state = doc.get("state", {}) if isinstance(doc, dict) else {}
        reported = (state.get("reported") or {}).get("devices") or {}
        desired = (state.get("desired") or {}).get("steam") or {}
        return {
            "reported": reported,
            "desired": desired,
            "version": doc.get("version") if isinstance(doc, dict) else None,
        }

    async def _poll_until_on(self, token: int) -> bool:
        """Real shadow reads. Optimistic ON is not treated as steaming."""
        polls = int(_STEAM_ON_TIMEOUT_S / _STEAM_ON_POLL_S)
        for _ in range(polls):
            if not self._token_ok(token):
                return False
            await asyncio.sleep(_STEAM_ON_POLL_S)
            if not self._token_ok(token):
                return False
            data = await self._read_shadow()
            if data and data["reported"].get(R_STEAM_STATUS) == STEAM_ON:
                self.async_set_updated_data(data)
                return True
        _LOGGER.warning(
            "%s did not report steaming within %ss; session settings were not sent",
            self.device.name,
            _STEAM_ON_TIMEOUT_S,
        )
        data = await self._read_shadow()
        if data and self._token_ok(token):
            self.async_set_updated_data(data)
        return False

    async def _confirm(self, token: int, predicate: Callable[[dict[str, Any]], bool]) -> bool:
        async def _matches() -> bool:
            data = await self._read_shadow()
            if data is None or not self._token_ok(token):
                return False
            self.async_set_updated_data(data)
            return predicate(data["reported"])

        if await _matches():
            return True
        polls = int(_CONFIRM_TIMEOUT_S / _CONFIRM_POLL_S)
        for _ in range(polls):
            if not self._token_ok(token):
                return False
            await asyncio.sleep(_CONFIRM_POLL_S)
            if await _matches():
                return True
        return False

    async def _send_time(self, minutes: int) -> bool:
        try:
            await self._send_command(
                lambda m=minutes: self.client.update_desired(
                    self.device.thing_name, steam_status=True, steam_time=m
                )
            )
        except HomeAssistantError:
            _LOGGER.exception(
                "Failed to send session length %s to %s", minutes, self.device.name
            )
            return False
        return True

    async def _send_temp(self, temp_f: int) -> bool:
        try:
            await self._send_command(
                lambda t=temp_f: self.client.update_desired(
                    self.device.thing_name, steam_status=True, steam_temp=t
                )
            )
        except HomeAssistantError:
            _LOGGER.exception(
                "Failed to send target %s F to %s", temp_f, self.device.name
            )
            return False
        return True

    async def _apply_minutes(self, minutes: int, token: int) -> None:
        """Nudge to a neighbor minute, then set the real length. One retry."""
        for attempt in (1, 2):
            if not self._token_ok(token):
                return
            nudge = _neighbor(minutes, MIN_SESSION_MINUTES, MAX_SESSION_MINUTES)
            _LOGGER.debug(
                "Setting %s session to %s min via nudge %s",
                self.device.name,
                minutes,
                nudge,
            )
            if not await self._send_time(nudge):
                return
            await asyncio.sleep(_NUDGE_GAP_S)
            if not self._token_ok(token) or not await self._send_time(minutes):
                return
            if await self._confirm(
                token, lambda reported, m=minutes: decode_hex_minutes(
                    reported.get(R_STEAM_TIME)
                ) == m
            ):
                return
            _LOGGER.warning(
                "%s session length is not %s minutes after attempt %s",
                self.device.name,
                minutes,
                attempt,
            )
        _LOGGER.warning(
            "%s session length was not confirmed at %s minutes",
            self.device.name,
            minutes,
        )

    async def _apply_temp(self, temp_f: int, token: int) -> None:
        """Nudge the setpoint by 1 F, then set it. One retry."""
        for attempt in (1, 2):
            if not self._token_ok(token):
                return
            nudge = _neighbor(temp_f, MIN_TARGET_F, MAX_TARGET_F)
            _LOGGER.debug(
                "Setting %s target to %s F (appSteamTemp %s) via nudge %s F",
                self.device.name,
                temp_f,
                (temp_f - 32) * 10,
                nudge,
            )
            if not await self._send_temp(nudge):
                return
            await asyncio.sleep(_NUDGE_GAP_S)
            if not self._token_ok(token) or not await self._send_temp(temp_f):
                return

            def _matches(reported: dict[str, Any], target: int = temp_f) -> bool:
                got = decode_setpoint_f(reported.get(R_STEAM_TEMP))
                return got is not None and int(round(got)) == target

            if await self._confirm(token, _matches):
                return
            raw = self.reported.get(R_STEAM_TEMP)
            _LOGGER.warning(
                "%s target is not %s F after attempt %s (deviceSteamTemp=%s)",
                self.device.name,
                temp_f,
                attempt,
                raw,
            )
        _LOGGER.warning(
            "%s target temperature was not confirmed at %s F",
            self.device.name,
            temp_f,
        )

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
        self._waiting_for_on = True
        try:
            if not await self._poll_until_on(token):
                return
            if not self._token_ok(token):
                return
            self._waiting_for_on = False
            # Time is ignored on the start write, so always send it once steam
            # is on. A saved setpoint is included when it differs from the
            # program value the generator is already reporting.
            await self._push_settings(token, do_minutes=True, do_temp=False)
        finally:
            if self._apply_token == token:
                self._waiting_for_on = False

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
