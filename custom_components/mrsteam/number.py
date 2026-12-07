"""Session length for the next MrSteam start."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from . import MrSteamConfigEntry
from .const import MAX_SESSION_MINUTES, MIN_SESSION_MINUTES
from .entity import MrSteamEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MrSteamConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([MrSteamSessionMinutes(entry.runtime_data)])


class _SessionMinutesData(ExtraStoredData):
    """User-chosen session length. ``None`` means "use the program name"."""

    def __init__(self, minutes: int | None) -> None:
        self.minutes = minutes

    def as_dict(self) -> dict[str, Any]:
        return {"minutes": self.minutes}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> _SessionMinutesData | None:
        if not isinstance(data, dict) or "minutes" not in data:
            return None
        minutes = data["minutes"]
        if minutes is None:
            return cls(None)
        if isinstance(minutes, bool):
            return None
        if isinstance(minutes, float) and minutes.is_integer():
            minutes = int(minutes)
        if not isinstance(minutes, int):
            return None
        if not MIN_SESSION_MINUTES <= minutes <= MAX_SESSION_MINUTES:
            return None
        return cls(minutes)


class MrSteamSessionMinutes(MrSteamEntity, NumberEntity, RestoreEntity):
    """Length, in minutes, sent as ``appSteamTime`` on the next start.

    Until this is set, a duration in the selected program name is used instead.
    Changing it does not write the shadow and does not alter a running session.
    """

    _attr_name = "Session minutes"
    _attr_translation_key = "session_minutes"
    _attr_icon = "mdi:timer-cog"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_min_value = MIN_SESSION_MINUTES
    _attr_native_max_value = MAX_SESSION_MINUTES
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    def __init__(self, coordinator) -> None:  # noqa: ANN001
        super().__init__(coordinator, "session_minutes")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.effective_session_minutes

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.set_session_minutes(value)

    @property
    def extra_restore_state_data(self) -> _SessionMinutesData:
        return _SessionMinutesData(self.coordinator.user_session_minutes)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        if extra is None:
            return
        data = _SessionMinutesData.from_dict(extra.as_dict())
        if data is None or data.minutes is None:
            return
        self.coordinator.restore_session_minutes(data.minutes)
