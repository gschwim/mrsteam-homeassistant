"""Session length and steam setpoint."""

from __future__ import annotations

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MrSteamConfigEntry
from .const import (
    MAX_SESSION_MINUTES,
    MAX_TARGET_F,
    MIN_SESSION_MINUTES,
    MIN_TARGET_F,
)
from .entity import MrSteamEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MrSteamConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            MrSteamSessionMinutes(coordinator),
            MrSteamTargetTemperature(coordinator),
        ]
    )


class MrSteamSessionMinutes(MrSteamEntity, RestoreNumber):
    """Minutes applied once the generator reports steaming. Default 60."""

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
    def native_value(self) -> float:
        return float(self.coordinator.session_minutes)

    async def async_added_to_hass(self) -> None:
        """Restore the last value. The platform writes state after this."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is None or last.native_value is None:
            return
        # Restore only; never publish to the unit at startup.
        self.coordinator.restore_session_minutes(last.native_value)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_session_minutes(value)


class MrSteamTargetTemperature(MrSteamEntity, RestoreNumber):
    """Steam setpoint in °F. Default is the program's reported deviceSteamTemp."""

    _attr_name = "Target temperature"
    _attr_translation_key = "target_temperature"
    _attr_icon = "mdi:thermometer"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_min_value = MIN_TARGET_F
    _attr_native_max_value = MAX_TARGET_F
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator) -> None:  # noqa: ANN001
        super().__init__(coordinator, "target_temperature")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.effective_target_f

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is None or last.native_value is None:
            return
        # Restore only; never publish to the unit at startup.
        self.coordinator.restore_target_temperature(last.native_value)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_target_temperature(value)
