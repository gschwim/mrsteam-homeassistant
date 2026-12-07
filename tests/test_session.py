"""Session length on start, and stop that waits for the generator."""

from __future__ import annotations

import json
import types
from concurrent.futures import Future
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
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
    format_app_steam_time,
)
from custom_components.mrsteam.const import (
    DOMAIN,
    KEY_APP_PROGRAM,
    KEY_APP_STEAM_STATUS,
    KEY_APP_STEAM_TIME,
    R_PROGRAM_LIST,
    R_STEAM_STATUS,
    STEAM_OFF,
    STEAM_ON,
)
from custom_components.mrsteam.coordinator import (
    _POST_COMMAND_DELAY,
    MrSteamCoordinator,
    parse_program_minutes,
)
from custom_components.mrsteam.number import MrSteamSessionMinutes, _SessionMinutesData

_LONG = {
    "id": 1,
    "program_name": "115F/60m",
    "add_time": 1_733_520_000,
    "profiles_id": 7,
}
_SHORT = {
    "id": 2,
    "program_name": "115F",
    "add_time": 60,
    "profiles_id": 7,
}
_HALF = {
    "id": 3,
    "program_name": "110F/30 min",
    "add_time": 1_700_000_000,
    "profiles_id": 7,
}


def _shadow(status: str, desired: dict | None = None) -> dict:
    return {
        "version": 4,
        "state": {
            "reported": {
                "devices": {
                    R_STEAM_STATUS: status,
                    R_PROGRAM_LIST: [_LONG, _SHORT, _HALF],
                }
            },
            "desired": {"steam": desired or {}},
        },
    }


@pytest.fixture
async def mrsteam(hass: HomeAssistant):
    """Build coordinators and cancel their settle timers at teardown."""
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
    desired_program: dict | None = None,
    shadow_status: str | None = None,
) -> tuple[MrSteamCoordinator, MagicMock]:
    client = MagicMock()
    client.get_shadow.return_value = _shadow(
        shadow_status if shadow_status is not None else status
    )
    device = MrSteamDevice(thing_name="su-1", device_id="su-1", name="Spa")
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="mrsteam-test")
    entry.add_to_hass(hass)
    coordinator = MrSteamCoordinator(hass, entry, client, device, 60)
    desired = {}
    if desired_program is not None:
        desired[KEY_APP_PROGRAM] = desired_program
    coordinator.data = {
        "reported": {
            R_STEAM_STATUS: status,
            R_PROGRAM_LIST: [_LONG, _SHORT, _HALF],
        },
        "desired": desired,
        "version": 1,
    }
    return coordinator, client


async def _advance(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()
    await hass.async_block_till_done()


# -- program names -----------------------------------------------------------
@pytest.mark.parametrize(
    ("name", "minutes"),
    [
        ("115F/60m", 60),
        ("115F/60M", 60),
        ("115F/60min", 60),
        ("115F/60mins", 60),
        ("115F/60 minutes", 60),
        ("110F/30 min", 30),
        ("45minutes", 45),
        ("60m", 60),
        ("1 min", 1),
        ("115F", None),
        ("default", None),
        ("25@45", None),
        ("115F/60", None),
        ("115F/0m", None),
        ("115F/61m", None),
        ("115F/60m extra", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_program_minutes(name, minutes):
    assert parse_program_minutes(name) == minutes


def test_add_time_is_not_a_duration():
    """A program named only by temperature must not use its timestamp."""
    assert parse_program_minutes(_SHORT["program_name"]) is None
    assert _SHORT["add_time"] == 60


# -- wire format -------------------------------------------------------------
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


def test_update_desired_sends_hex_session_length():
    client, published = _capturing_client()
    client.update_desired(
        "su-1",
        steam_status=True,
        program=_LONG,
        steam_time=60,
    )
    body = json.loads(published["payload"])
    assert published["topic"] == "$aws/things/su-1/shadow/update"
    assert body["clientToken"] == "app-su-1"
    assert body["state"]["desired"]["steam"] == {
        KEY_APP_STEAM_STATUS: True,
        KEY_APP_PROGRAM: _LONG,
        KEY_APP_STEAM_TIME: "003C",
    }


def test_update_desired_omits_session_length_when_unset():
    client, published = _capturing_client()
    client.update_desired("su-1", steam_status=False)
    steam = json.loads(published["payload"])["state"]["desired"]["steam"]
    assert steam == {KEY_APP_STEAM_STATUS: False}
    assert KEY_APP_STEAM_TIME not in steam


def test_update_desired_rejects_session_length_before_connecting():
    client, published = _capturing_client()
    called = {"connect": False}
    real = client._connect

    def _connect(client_id):  # noqa: ANN001
        called["connect"] = True
        return real(client_id)

    client._connect = _connect  # type: ignore[method-assign]
    with pytest.raises(MrSteamError):
        client.update_desired("su-1", steam_status=True, steam_time=0)
    assert called["connect"] is False
    assert published == {}


# -- coordinator -------------------------------------------------------------
async def test_start_sends_duration_from_program_name(mrsteam):
    coordinator, client = mrsteam(desired_program=_LONG)
    await coordinator.async_set_steam(True)
    client.update_desired.assert_called_once_with(
        "su-1",
        steam_status=True,
        program=_LONG,
        steam_time=60,
    )
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_ON


async def test_start_prefers_session_minutes_over_program_name(mrsteam):
    coordinator, client = mrsteam(desired_program=_LONG)
    coordinator.set_session_minutes(45.0)
    assert coordinator.user_session_minutes == 45
    await coordinator.async_set_steam(True)
    assert client.update_desired.call_args.kwargs["steam_time"] == 45


async def test_start_omits_time_when_program_has_no_duration(mrsteam):
    coordinator, client = mrsteam(desired_program=_SHORT)
    assert coordinator.effective_session_minutes is None
    await coordinator.async_set_steam(True)
    assert client.update_desired.call_args.kwargs["steam_time"] is None


async def test_start_without_a_program_does_not_publish(mrsteam):
    coordinator, client = mrsteam()
    coordinator.data = {"reported": {}, "desired": {}, "version": 1}
    with pytest.raises(HomeAssistantError, match="No steam programs"):
        await coordinator.async_set_steam(True)
    client.update_desired.assert_not_called()


@pytest.mark.parametrize("bad", [0, 61, 30.5, True, "45"])
def test_set_session_minutes_rejects_out_of_range(hass: HomeAssistant, bad):
    coordinator, _client = _coordinator(hass, desired_program=_LONG)
    with pytest.raises(HomeAssistantError):
        coordinator.set_session_minutes(bad)  # type: ignore[arg-type]


async def test_selecting_a_program_updates_the_fallback_length(mrsteam):
    coordinator, client = mrsteam(desired_program=_SHORT)
    await coordinator.async_set_program("115F/60m")
    client.update_desired.assert_called_once_with("su-1", program=_LONG)
    assert "steam_time" not in client.update_desired.call_args.kwargs
    assert coordinator.current_program_name == "115F/60m"
    assert coordinator.effective_session_minutes == 60

    await coordinator.async_set_program("110F/30 min")
    assert coordinator.effective_session_minutes == 30


async def test_session_minutes_override_survives_program_change(mrsteam):
    coordinator, _client = mrsteam(desired_program=_LONG)
    coordinator.set_session_minutes(45)
    await coordinator.async_set_program("110F/30 min")
    assert coordinator.user_session_minutes == 45
    assert coordinator.effective_session_minutes == 45


async def test_stop_does_not_flip_the_switch_off(mrsteam):
    coordinator, client = mrsteam(status=STEAM_ON, desired_program=_LONG)
    await coordinator.async_set_steam(False)
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_ON
    client.update_desired.assert_called_once_with("su-1", steam_status=False)


async def test_stop_retries_once_when_confirm_still_shows_running(hass, mrsteam):
    coordinator, client = mrsteam(
        status=STEAM_ON, shadow_status=STEAM_ON, desired_program=_LONG
    )
    await coordinator.async_set_steam(False)
    client.update_desired.reset_mock()

    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_called_once_with("su-1", steam_status=False)
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_ON

    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_not_called()


async def test_stop_does_not_retry_when_generator_reports_off(hass, mrsteam):
    coordinator, client = mrsteam(
        status=STEAM_ON, shadow_status=STEAM_OFF, desired_program=_LONG
    )
    await coordinator.async_set_steam(False)
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_not_called()
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_OFF


async def test_stop_retries_when_the_confirm_read_fails(hass, mrsteam):
    coordinator, client = mrsteam(status=STEAM_ON, desired_program=_LONG)
    client.get_shadow.side_effect = MrSteamError("shadow timeout")
    await coordinator.async_set_steam(False)
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_called_once_with("su-1", steam_status=False)
    assert coordinator.reported[R_STEAM_STATUS] == STEAM_ON


async def test_program_change_does_not_cancel_the_stop_retry(hass, mrsteam):
    coordinator, client = mrsteam(
        status=STEAM_ON, shadow_status=STEAM_ON, desired_program=_LONG
    )
    await coordinator.async_set_steam(False)
    await coordinator.async_set_program("110F/30 min")
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    client.update_desired.assert_called_once_with("su-1", steam_status=False)


async def test_a_newer_start_cancels_the_stop_retry(hass, mrsteam):
    coordinator, client = mrsteam(
        status=STEAM_ON, shadow_status=STEAM_ON, desired_program=_LONG
    )
    await coordinator.async_set_steam(False)
    await coordinator.async_set_steam(True)
    client.update_desired.reset_mock()
    await _advance(hass, _POST_COMMAND_DELAY + 2)
    assert client.update_desired.call_count == 0


# -- number entity -----------------------------------------------------------
def test_session_minutes_entity_uses_override_then_program_name(hass: HomeAssistant):
    coordinator, _client = _coordinator(hass, desired_program=_LONG)
    entity = MrSteamSessionMinutes(coordinator)
    assert entity.native_value == 60
    assert entity.native_min_value == 1
    assert entity.native_max_value == 60
    coordinator.set_session_minutes(25)
    assert entity.native_value == 25
    assert entity.extra_restore_state_data.as_dict() == {"minutes": 25}


def test_session_minutes_restore_data_ignores_garbage():
    assert _SessionMinutesData.from_dict({"minutes": 40}).minutes == 40
    assert _SessionMinutesData.from_dict({"minutes": 40.0}).minutes == 40
    assert _SessionMinutesData.from_dict({"minutes": 40.5}) is None
    assert _SessionMinutesData.from_dict({"minutes": None}).minutes is None
    assert _SessionMinutesData.from_dict({}) is None
    assert _SessionMinutesData.from_dict({"minutes": 0}) is None
    assert _SessionMinutesData.from_dict({"minutes": True}) is None
    assert _SessionMinutesData.from_dict({"minutes": "60"}) is None


async def test_session_minutes_restores_a_user_value(hass: HomeAssistant, mrsteam):
    coordinator, _client = mrsteam(desired_program=_LONG)
    entity = MrSteamSessionMinutes(coordinator)
    entity.entity_id = "number.spa_session_minutes"
    entity.hass = hass
    mock_restore_cache_with_extra_data(
        hass,
        ((State("number.spa_session_minutes", "60"), {"minutes": 40}),),
    )
    await entity.async_added_to_hass()
    await hass.async_block_till_done()
    assert coordinator.user_session_minutes == 40
    assert entity.native_value == 40


async def test_session_minutes_does_not_restore_an_unset_value(
    hass: HomeAssistant, mrsteam
):
    coordinator, _client = mrsteam(desired_program=_LONG)
    entity = MrSteamSessionMinutes(coordinator)
    entity.entity_id = "number.spa_session_minutes"
    entity.hass = hass
    mock_restore_cache_with_extra_data(
        hass,
        ((State("number.spa_session_minutes", "60"), {"minutes": None}),),
    )
    await entity.async_added_to_hass()
    await hass.async_block_till_done()
    assert coordinator.user_session_minutes is None
    assert entity.native_value == 60
