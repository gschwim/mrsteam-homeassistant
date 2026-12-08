"""Session length, target temperature, and stop confirmation."""

from __future__ import annotations

import asyncio
import json
import types
from concurrent.futures import Future
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.components.number import NumberExtraStoredData
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.mrsteam.api import (
    MrSteamClient,
    MrSteamDevice,
    MrSteamError,
    decode_setpoint_f,
    encode_setpoint_raw,
    format_app_steam_time,
    temp_wire_attempts,
)
from custom_components.mrsteam.const import (
    DOMAIN,
    KEY_APP_PROGRAM,
    KEY_APP_STEAM_STATUS,
    KEY_APP_STEAM_TEMP,
    KEY_APP_STEAM_TIME,
    MAX_SESSION_MINUTES,
    MAX_TARGET_F,
    MIN_SESSION_MINUTES,
    MIN_TARGET_F,
    R_PROGRAM_LIST,
    R_STEAM_STATUS,
    R_STEAM_TEMP,
    R_STEAM_TIME,
    STEAM_OFF,
    STEAM_ON,
)
from custom_components.mrsteam.coordinator import _POST_COMMAND_DELAY, MrSteamCoordinator
from custom_components.mrsteam.number import (
    MrSteamSessionMinutes,
    MrSteamTargetTemperature,
)
from custom_components.mrsteam.sensor import SENSORS

_PROGRAM = {
    "id": 1,
    "program_name": "115F/60m",
    "add_time": 1_733_520_000,
    "profiles_id": 7,
}


def _shadow(status: str, *, time: str = "0014", temp: str = "830") -> dict:
    return {
        "version": 4,
        "state": {
            "reported": {
                "devices": {
                    R_STEAM_STATUS: status,
                    R_STEAM_TIME: time,
                    R_STEAM_TEMP: temp,
                    R_PROGRAM_LIST: [_PROGRAM],
                }
            },
            "desired": {"steam": {}},
        },
    }


@pytest.fixture
def fast_sleep(monkeypatch):
    """Skip real waits and advance the coordinator clock by the same amount."""
    clock = {"t": 1_000_000.0}

    def _monotonic() -> float:
        return clock["t"]

    async def _sleep(seconds: float) -> None:
        clock["t"] += seconds

    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.time.monotonic", _monotonic
    )
    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.asyncio.sleep", _sleep
    )
    return clock


@pytest.fixture
async def mrsteam(hass: HomeAssistant):
    created: list[MrSteamCoordinator] = []

    def _make(**kwargs):
        coordinator, client = _coordinator(hass, **kwargs)
        created.append(coordinator)
        return coordinator, client

    yield _make
    for coordinator in created:
        await coordinator.async_shutdown()


def _coordinator(
    hass: HomeAssistant,
    *,
    status: str = STEAM_OFF,
    time: str = "0014",
    temp: str = "830",
) -> tuple[MrSteamCoordinator, MagicMock]:
    client = MagicMock()
    client.get_shadow.return_value = _shadow(status, time=time, temp=temp)
    device = MrSteamDevice(thing_name="su-1", device_id="su-1", name="Spa")
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="mrsteam-test")
    entry.add_to_hass(hass)
    coordinator = MrSteamCoordinator(hass, entry, client, device, 60)
    coordinator.data = {
        "reported": {
            R_STEAM_STATUS: status,
            R_STEAM_TIME: time,
            R_STEAM_TEMP: temp,
            R_PROGRAM_LIST: [_PROGRAM],
        },
        "desired": {KEY_APP_PROGRAM: _PROGRAM},
        "version": 1,
    }
    return coordinator, client


def _live_device(client: MagicMock, *, accept_time: bool = True, accept_temp: bool = True):
    """Shadow that turns on at the start command and records later writes."""
    box = {"status": STEAM_OFF, "time": "0014", "temp": "830"}

    def get_shadow(_thing):
        return _shadow(box["status"], time=box["time"], temp=box["temp"])

    def update_desired(_thing, **kwargs):
        if kwargs.get("steam_status") is True and kwargs.get("program") is not None:
            box["status"] = STEAM_ON
        if accept_time and kwargs.get("steam_time") is not None and "program" not in kwargs:
            box["time"] = format(int(kwargs["steam_time"]), "04X")
            box["status"] = STEAM_ON
        wire = kwargs.get("steam_temp_wire")
        if accept_temp and wire is not None:
            text = str(wire)
            base = 16 if any(c in text.upper() for c in "ABCDEF") else 10
            box["temp"] = str(int(text, base))
            box["status"] = STEAM_ON

    client.get_shadow.side_effect = get_shadow
    client.update_desired.side_effect = update_desired
    return box


def _calls(client: MagicMock) -> list[dict]:
    return [call.kwargs for call in client.update_desired.call_args_list]


async def _advance(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()
    await hass.async_block_till_done()


# -- encodings ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("minutes", "encoded"),
    [(1, "0001"), (20, "0014"), (60, "003C")],
)
def test_format_app_steam_time(minutes, encoded):
    assert format_app_steam_time(minutes) == encoded
    assert KEY_APP_STEAM_TIME == "appSteamTime"


@pytest.mark.parametrize("minutes", [0, -1, 61, True, False, 60.0, "60", None])
def test_format_app_steam_time_rejects_bad_values(minutes):
    with pytest.raises(MrSteamError):
        format_app_steam_time(minutes)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "deg_f"),
    [("830", 115.0), (830, 115.0), ("740", 106.0), ("380", 70.0)],
)
def test_setpoint_scale(raw, deg_f):
    assert decode_setpoint_f(raw) == deg_f
    assert encode_setpoint_raw(int(deg_f)) == int(str(raw), 10)
    assert KEY_APP_STEAM_TEMP == "appSteamTemp"


def _capturing_client():
    published: dict = {}

    class _Conn:
        def publish(self, topic, payload, qos):  # noqa: ANN001
            published["topic"] = topic
            published["payload"] = payload
            fut: Future = Future()
            fut.set_result(None)
            return fut, None

        def disconnect(self):
            fut: Future = Future()
            fut.set_result(None)
            return fut

    client = MrSteamClient(email="e@example.com", password=None)
    client._id_token = "tok"
    mqtt = types.SimpleNamespace(QoS=types.SimpleNamespace(AT_LEAST_ONCE=1))
    client._connect = lambda _client_id: (_Conn(), mqtt)  # type: ignore[method-assign]
    return client, published


def test_update_desired_encodes_time_and_setpoint_with_status_on():
    client, published = _capturing_client()
    client.update_desired("su-1", steam_status=True, steam_time=60, steam_temp=115)
    steam = json.loads(published["payload"])["state"]["desired"]["steam"]
    assert steam == {
        KEY_APP_STEAM_STATUS: True,
        KEY_APP_STEAM_TIME: "003C",
        KEY_APP_STEAM_TEMP: 830,
    }


def test_update_desired_start_omits_time_and_temperature():
    client, published = _capturing_client()
    client.update_desired("su-1", steam_status=True, program=_PROGRAM)
    steam = json.loads(published["payload"])["state"]["desired"]["steam"]
    assert steam == {KEY_APP_STEAM_STATUS: True, KEY_APP_PROGRAM: _PROGRAM}


def test_temp_wire_matches_reported_type_then_tries_other_forms():
    # 113 F -> raw 810. Reported "830" is a 3-digit decimal string.
    assert temp_wire_attempts(113, "830") == ["810", "0810", "032A"]
    # An int report keeps the first write an int, like keepir's payload.
    assert temp_wire_attempts(113, 830) == [810, "0810", "032A"]
    assert temp_wire_attempts(115, None)[0] == 830


def test_target_sensor_uses_fahrenheit_and_keeps_its_key():
    sensor = next(item for item in SENSORS if item.key == "steam_temperature")
    assert sensor.name == "Target temperature"
    assert sensor.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
    assert sensor.value_fn({R_STEAM_TEMP: "830"}) == 115.0


# -- start / live updates ----------------------------------------------------
async def test_start_sends_program_then_time_after_steam_is_on(
    hass: HomeAssistant, mrsteam, fast_sleep
):
    coordinator, client = mrsteam()
    _live_device(client)
    await coordinator.async_set_steam(True)
    await hass.async_block_till_done()
    calls = _calls(client)
    assert calls[0]["steam_status"] is True
    assert calls[0]["program"] == _PROGRAM
    assert "steam_time" not in calls[0]
    assert "steam_temp" not in calls[0]
    assert [call["steam_time"] for call in calls[1:]] == [60]
    assert all(
        "steam_status" not in call and "program" not in call for call in calls[1:]
    )
    assert coordinator.reported[R_STEAM_TIME] == "003C"


async def test_start_also_pushes_a_different_saved_setpoint(
    hass: HomeAssistant, mrsteam, fast_sleep
):
    coordinator, client = mrsteam()
    coordinator.restore_target_temperature(110)
    _live_device(client)
    await coordinator.async_set_steam(True)
    await hass.async_block_till_done()
    temps = [
        call.get("steam_temp_wire")
        for call in _calls(client)
        if "steam_temp_wire" in call
    ]
    assert temps == ["780"]


async def test_start_leaves_a_matching_setpoint_alone(
    hass: HomeAssistant, mrsteam, fast_sleep
):
    coordinator, client = mrsteam(temp="830")
    coordinator.restore_target_temperature(115)
    _live_device(client)
    await coordinator.async_set_steam(True)
    await hass.async_block_till_done()
    assert all("steam_temp" not in call for call in _calls(client))


async def test_time_is_retried_once_when_the_generator_keeps_the_old_length(
    hass: HomeAssistant, mrsteam, fast_sleep, caplog
):
    coordinator, client = mrsteam()
    _live_device(client, accept_time=False)
    await coordinator.async_set_steam(True)
    await hass.async_block_till_done()
    times = [call.get("steam_time") for call in _calls(client) if "steam_time" in call]
    assert times == [60, 60, 60]
    assert "not confirmed at 60 minutes" in caplog.text


async def test_status_check_off_cancels_deferred_writes(
    hass: HomeAssistant, mrsteam, fast_sleep, caplog
):
    coordinator, client = mrsteam()
    await coordinator.async_set_steam(True)
    await hass.async_block_till_done()
    assert all("steam_time" not in call for call in _calls(client))
    assert all(call.get("steam_status") is not True or "program" in call for call in _calls(client))
    assert "cancelling deferred writes" in caplog.text


async def test_stop_at_60s_sends_no_session_write_afterward(
    hass: HomeAssistant, mrsteam, monkeypatch
):
    clock = {"t": 1_000_000.0}
    entered = asyncio.Event()
    release = asyncio.Event()

    def _monotonic() -> float:
        return clock["t"]

    async def _sleep(seconds: float) -> None:
        start = coordinator._started_at
        if start is not None and clock["t"] < start + 60 <= clock["t"] + seconds:
            clock["t"] = start + 60
            entered.set()
            await release.wait()
            return
        clock["t"] += seconds

    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.time.monotonic", _monotonic
    )
    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.asyncio.sleep", _sleep
    )
    coordinator, client = mrsteam()
    _live_device(client)
    await coordinator.async_set_steam(True)
    await entered.wait()
    await coordinator.async_set_steam(False)
    release.set()
    await hass.async_block_till_done()
    assert all("steam_time" not in call for call in _calls(client))
    assert all("steam_temp_wire" not in call for call in _calls(client))
    assert [call.get("steam_status") for call in _calls(client)] == [True, False]


async def test_start_waits_until_90s_before_the_time_write(
    hass: HomeAssistant, mrsteam, monkeypatch
):
    clock = {"t": 1_000_000.0}
    slept: list[float] = []

    def _monotonic() -> float:
        return clock["t"]

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.time.monotonic", _monotonic
    )
    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.asyncio.sleep", _sleep
    )
    coordinator, client = mrsteam()
    _live_device(client)
    await coordinator.async_set_steam(True)
    await hass.async_block_till_done()
    assert slept[0] == pytest.approx(25, abs=0.1)
    assert slept[1] == pytest.approx(65, abs=0.1)
    assert 15 in slept


async def test_change_during_the_first_90s_uses_the_latest_minutes(
    hass: HomeAssistant, mrsteam, monkeypatch
):
    clock = {"t": 1_000_000.0}
    hold = asyncio.Event()
    sleeps = {"n": 0}

    def _monotonic() -> float:
        return clock["t"]

    async def _sleep(seconds: float) -> None:
        sleeps["n"] += 1
        if sleeps["n"] == 1:
            await hold.wait()
        clock["t"] += seconds

    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.time.monotonic", _monotonic
    )
    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.asyncio.sleep", _sleep
    )
    coordinator, client = mrsteam()
    _live_device(client)
    await coordinator.async_set_steam(True)
    await asyncio.sleep(0)
    await coordinator.async_set_session_minutes(45)
    assert all("steam_time" not in call for call in _calls(client))
    hold.set()
    await hass.async_block_till_done()
    times = [call.get("steam_time") for call in _calls(client) if "steam_time" in call]
    assert times == [45]


async def test_coordinator_poll_does_not_read_during_quiet(mrsteam, fast_sleep):
    coordinator, client = mrsteam()
    coordinator._quiet_until = fast_sleep["t"] + 50
    await coordinator._async_update_data()
    client.get_shadow.assert_not_called()


async def test_changing_minutes_while_steaming_pushes_the_new_length(
    hass: HomeAssistant, mrsteam, fast_sleep
):
    coordinator, client = mrsteam(status=STEAM_ON)
    _live_device(client)
    client.get_shadow.side_effect = None
    box = {"time": "0014"}

    def get_shadow(_thing):
        return _shadow(STEAM_ON, time=box["time"])

    def update_desired(_thing, **kwargs):
        if kwargs.get("steam_time") is not None:
            box["time"] = format(int(kwargs["steam_time"]), "04X")

    client.get_shadow.side_effect = get_shadow
    client.update_desired.side_effect = update_desired
    await coordinator.async_set_session_minutes(45)
    await hass.async_block_till_done()
    assert [call.get("steam_time") for call in _calls(client)] == [45]
    assert all("program" not in call for call in _calls(client))


async def test_changing_minutes_while_off_does_not_write(
    hass: HomeAssistant, mrsteam, fast_sleep
):
    coordinator, client = mrsteam(status=STEAM_OFF)
    await coordinator.async_set_session_minutes(45)
    await hass.async_block_till_done()
    client.update_desired.assert_not_called()
    assert coordinator.session_minutes == 45


async def test_changing_target_while_steaming_pushes_only_temperature(
    hass: HomeAssistant, mrsteam, fast_sleep
):
    coordinator, client = mrsteam(status=STEAM_ON, temp="830")
    box = {"temp": "830"}

    def get_shadow(_thing):
        return _shadow(STEAM_ON, temp=box["temp"])

    def update_desired(_thing, **kwargs):
        wire = kwargs.get("steam_temp_wire")
        if wire is not None:
            text = str(wire)
            base = 16 if any(c in text.upper() for c in "ABCDEF") else 10
            box["temp"] = str(int(text, base))

    client.get_shadow.side_effect = get_shadow
    client.update_desired.side_effect = update_desired
    await coordinator.async_set_target_temperature(110)
    await hass.async_block_till_done()
    calls = _calls(client)
    assert [call.get("steam_temp_wire") for call in calls] == ["780"]
    assert all("steam_time" not in call for call in calls)
    assert coordinator.reported[R_STEAM_TEMP] == "780"


@pytest.mark.parametrize(
    ("setter", "bad"),
    [
        ("async_set_session_minutes", 0),
        ("async_set_session_minutes", 61),
        ("async_set_target_temperature", 69),
        ("async_set_target_temperature", 121),
    ],
)
async def test_ranges_are_rejected(mrsteam, setter, bad):
    coordinator, _client = mrsteam()
    with pytest.raises(HomeAssistantError):
        await getattr(coordinator, setter)(bad)


async def test_stop_cancels_a_time_write(hass: HomeAssistant, mrsteam, monkeypatch):
    coordinator, client = mrsteam()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _hold(_seconds: float) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr(
        "custom_components.mrsteam.coordinator.asyncio.sleep", _hold
    )
    await coordinator.async_set_steam(True)
    await entered.wait()
    await coordinator.async_set_steam(False)
    release.set()
    await hass.async_block_till_done()
    assert all("steam_time" not in call for call in _calls(client))


# -- stop --------------------------------------------------------------------
async def test_stop_does_not_flip_the_switch_off(mrsteam):
    coordinator, client = mrsteam(status=STEAM_ON)
    await coordinator.async_set_steam(False)
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_ON
    client.update_desired.assert_called_once_with("su-1", steam_status=False)


async def test_stop_retries_once_when_confirm_still_shows_running(hass, mrsteam):
    coordinator, client = mrsteam(status=STEAM_ON)
    client.get_shadow.return_value = _shadow(STEAM_ON)
    await coordinator.async_set_steam(False)
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_called_once_with("su-1", steam_status=False)
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_not_called()


async def test_stop_does_not_retry_when_generator_reports_off(hass, mrsteam):
    coordinator, client = mrsteam(status=STEAM_ON)
    client.get_shadow.return_value = _shadow(STEAM_OFF)
    await coordinator.async_set_steam(False)
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_not_called()
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_OFF


# -- entities ----------------------------------------------------------------
def test_session_minutes_defaults_to_60_and_ignores_the_program_name(mrsteam):
    coordinator, _client = mrsteam()
    entity = MrSteamSessionMinutes(coordinator)
    assert entity.native_value == 60
    assert entity.native_min_value == MIN_SESSION_MINUTES
    assert entity.native_max_value == MAX_SESSION_MINUTES
    assert entity.native_unit_of_measurement == UnitOfTime.MINUTES
    assert coordinator.session_minutes == 60


def test_target_temperature_defaults_to_the_reported_setpoint(mrsteam):
    coordinator, _client = mrsteam(temp="830")
    entity = MrSteamTargetTemperature(coordinator)
    assert entity.native_value == 115.0
    assert entity.native_min_value == 70
    assert entity.native_max_value == 120
    assert entity.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
    coordinator.restore_target_temperature(110)
    assert entity.native_value == 110
    assert entity.native_min_value == MIN_TARGET_F
    assert entity.native_max_value == MAX_TARGET_F


def _number_extra(value: float, unit: str, low: float, high: float) -> dict:
    return NumberExtraStoredData(high, low, 1, unit, value).as_dict()


async def test_session_minutes_restores(hass: HomeAssistant, mrsteam):
    coordinator, _client = mrsteam()
    entity = MrSteamSessionMinutes(coordinator)
    entity.entity_id = "number.spa_session_minutes"
    entity.hass = hass
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State("number.spa_session_minutes", "60"),
                _number_extra(40, UnitOfTime.MINUTES, 1, 60),
            ),
        ),
    )
    await entity.async_added_to_hass()
    await hass.async_block_till_done()
    assert coordinator.session_minutes == 40
    assert entity.native_value == 40


async def test_target_temperature_restores(hass: HomeAssistant, mrsteam):
    coordinator, _client = mrsteam(temp="830")
    entity = MrSteamTargetTemperature(coordinator)
    entity.entity_id = "number.spa_target_temperature"
    entity.hass = hass
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State("number.spa_target_temperature", "115"),
                _number_extra(110, UnitOfTemperature.FAHRENHEIT, 70, 120),
            ),
        ),
    )
    await entity.async_added_to_hass()
    await hass.async_block_till_done()
    assert coordinator.target_temperature_f == 110
    assert entity.native_value == 110
