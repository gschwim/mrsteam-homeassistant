"""Data update coordinator for MrSteam iSteamX."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import MrSteamAuthError, MrSteamClient, MrSteamDevice, MrSteamError
from .const import (
    DOMAIN,
    KEY_APP_PROGRAM,
    MAX_SESSION_MINUTES,
    MIN_SESSION_MINUTES,
    R_PROGRAM_LIST,
    R_STEAM_STATUS,
    STEAM_ON,
)

_LOGGER = logging.getLogger(__name__)

# After a command we must NOT immediately poll: a status read connects as
# thingName, which briefly kicks the device offline and would interrupt it
# processing the command. Give it an uninterrupted window, then confirm.
_POST_COMMAND_DELAY = 15

# A duration at the end of a program name: "115F/60m", "30 min", "45 minutes".
# add_time on the program object is a created-at timestamp, not a length.
_PROGRAM_MINUTES_RE = re.compile(
    r"(?i)(?:^|[/_\-\s])(\d+)\s*m(?:in(?:ute)?s?)?\s*$"
)


def parse_program_minutes(name: str | None) -> int | None:
    """Return a session length encoded in a program name, or None.

    Names with no trailing duration, and durations outside
    ``MIN_SESSION_MINUTES``..``MAX_SESSION_MINUTES``, return None so a start
    leaves the generator's previous length alone.
    """
    if not name:
        return None
    match = _PROGRAM_MINUTES_RE.search(name)
    if not match:
        return None
    minutes = int(match.group(1))
    if MIN_SESSION_MINUTES <= minutes <= MAX_SESSION_MINUTES:
        return minutes
    _LOGGER.debug(
        "Ignoring program duration %s minutes in %r; allowed range is %s-%s",
        minutes,
        name,
        MIN_SESSION_MINUTES,
        MAX_SESSION_MINUTES,
    )
    return None


def _whole_session_minutes(minutes: int | float) -> int:
    """Validate a user-entered session length."""
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
        raise HomeAssistantError("Session length must be a whole number of minutes")
    if isinstance(minutes, float) and not minutes.is_integer():
        raise HomeAssistantError("Session length must be a whole number of minutes")
    whole = int(minutes)
    if not MIN_SESSION_MINUTES <= whole <= MAX_SESSION_MINUTES:
        raise HomeAssistantError(
            "Session length must be "
            f"{MIN_SESSION_MINUTES}-{MAX_SESSION_MINUTES} minutes"
        )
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
        # Set from the Session minutes entity. None means "use the program name".
        self._user_session_minutes: int | None = None
        self._pending_unsub: Callable[[], None] | None = None
        self._command_gen = 0

    async def async_shutdown(self) -> None:
        """Cancel a pending confirm before the coordinator stops."""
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

    # -- session length ------------------------------------------------------
    @property
    def user_session_minutes(self) -> int | None:
        """Minutes explicitly chosen in Home Assistant, if any."""
        return self._user_session_minutes

    def set_session_minutes(self, minutes: int | float) -> None:
        """Remember the length of the next start. Does not write the shadow."""
        self._user_session_minutes = _whole_session_minutes(minutes)
        self.async_update_listeners()

    def restore_session_minutes(self, minutes: int) -> None:
        """Apply a restored length without notifying listeners.

        Called from the number entity while it is being added; the platform
        writes entity state after ``async_added_to_hass`` returns.
        """
        self._user_session_minutes = _whole_session_minutes(minutes)

    def minutes_for_program(self, program: dict[str, Any] | None) -> int | None:
        """Minutes to send with a start, or None to keep the previous length.

        An explicit Session minutes value wins. Otherwise a duration in the
        program name is used. With neither, the caller omits ``appSteamTime``.
        """
        if self._user_session_minutes is not None:
            return self._user_session_minutes
        if not program:
            return None
        name = program.get("program_name")
        return parse_program_minutes(name if isinstance(name, str) else None)

    @property
    def effective_session_minutes(self) -> int | None:
        """Length the next start would send for the currently selected program."""
        return self.minutes_for_program(self.selected_program)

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

    async def async_set_steam(self, on: bool) -> None:
        """Start or stop steam (command via a unique app-*-dev client)."""
        if on:
            program = self.selected_program
            if program is None:
                raise HomeAssistantError(
                    "No steam programs available to start; create one in the app first"
                )
            minutes = self.minutes_for_program(program)
            self._command_gen += 1
            self._cancel_pending()
            await self._send_command(
                lambda p=program, m=minutes: self.client.update_desired(
                    self.device.thing_name,
                    steam_status=True,
                    program=p,
                    steam_time=m,
                )
            )
            # Optimistic ON is safe; the settle read corrects it if the start
            # did not take. Optimistic OFF is not: a local off that the
            # generator ignored made the switch and Steaming sensor flip off
            # and back on while the unit kept running.
            self._store_desired_program(program)
            self._optimistic_status(STEAM_ON)
            self._call_later(self._refresh_after_settle)
            return

        self._command_gen += 1
        generation = self._command_gen
        self._cancel_pending()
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
