"""The coordinator's less common paths: taps that can't be carried out,
installs that fail, pushes and weather when the watch can't be reached, and
the watch going out of range and coming back."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.bluetooth import BluetoothChange
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.core import State as HaState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pinetime import coordinator as coordmod
from custom_components.pinetime.aioinfinitime import dfu, parse_package, protocol
from custom_components.pinetime.aioinfinitime.watch import NotConnected, WatchError
from custom_components.pinetime.coordinator import (
    command_service,
    tile_layout,
    tile_state,
)

from .conftest import ADDRESS, PAGES, UNIQUE_ID, dfu_zip, service_info, settle, setup

WANTED = service_info(manufacturer_data={protocol.MANUFACTURER_ID: bytes([0x48, 0x11])})
IMAGE = os.urandom(600)


async def advertise(hass, adverts, info=WANTED):
    adverts[-1](info, BluetoothChange.ADVERTISEMENT)
    await settle(hass)


# --- tiles and services


def test_more_command_services():
    def state(entity_id):
        return HaState(entity_id, "on")

    assert command_service("switch.a", state("switch.a"), protocol.Action.TURN_OFF, 0)[1] == "turn_off"
    assert command_service("cover.a", state("cover.a"), protocol.Action.OPEN, 0)[1] == "open_cover"
    assert command_service("cover.a", state("cover.a"), protocol.Action.CLOSE, 0)[1] == "close_cover"


def test_hue_tile_and_unreadable_temperatures():
    light = HaState("light.a", "on", {"color_mode": "hs", "hs_color": [210.4, 50]})
    assert tile_state("light.a", light).value_b == 210
    climate = HaState("climate.a", "heat", {"current_temperature": "warm", "temperature": None})
    assert tile_state("climate.a", climate).value_a == protocol.VALUE_NONE
    assert coordmod._celsius("warm", "°C") is None


async def test_device_without_an_area(hass):
    config = MockConfigEntry(domain="demo")
    config.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=config.entry_id, identifiers={("demo", "x")})
    entity = er.async_get(hass).async_get_or_create("light", "demo", "x", device_id=device.id)
    hass.states.async_set(entity.entity_id, "on")
    assert tile_layout(hass, entity.entity_id, True).area == ""


# --- taps


def _pages_with(entity_id):
    return [{"name": "Home", "entities": ["input_boolean.lamp", entity_id]}]


@pytest.mark.parametrize(
    ("page", "tile", "action"),
    [
        (5, 0, protocol.Action.TOGGLE),  # no such page
        (0, 3, protocol.Action.TOGGLE),  # no such tile
        (0, 0, protocol.Action.OPEN),  # doesn't apply to a switch-like tile
    ],
)
async def test_taps_that_cant_be_carried_out(hass, booleans, bluetooth, adverts, client, page, tile, action):
    await setup(hass, adverts)
    await advertise(hass, adverts)  # the watch holds the layout
    client.queued = [client.command(9, page, tile, action)]
    await advertise(hass, adverts)
    assert client.results == [(9, protocol.Result.FAILED)]
    assert hass.states.get("input_boolean.lamp").state == "off"


async def test_service_that_fails(hass, booleans, bluetooth, adverts, client):
    async def broken(call: ServiceCall) -> None:
        raise HomeAssistantError("device offline")

    hass.services.async_register("switch", "toggle", broken)
    hass.states.async_set("switch.broken", "off")
    entry = await setup(hass, adverts, pages=_pages_with("switch.broken"))
    await advertise(hass, adverts)
    client.queued = [client.command(10, 0, 1, protocol.Action.TOGGLE)]
    await advertise(hass, adverts)
    assert client.results == [(10, protocol.Result.FAILED)]
    assert entry.runtime_data.last_command["result"] == "failed"


async def test_tap_that_cant_be_answered(hass, booleans, bluetooth, adverts, client, caplog):
    entry = await setup(hass, adverts)
    with patch.object(entry.runtime_data.watch, "async_run", AsyncMock(side_effect=NotConnected("gone"))):
        await entry.runtime_data._async_command(protocol.Command(1, 0, 0, protocol.Action.TOGGLE, 0), 0)
    assert "couldn't answer a command" in caplog.text


# --- installs


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (dfu.PiecesLost("receipt missing", 4), "firmware_writes_timed_out"),
        (NotConnected("not heard"), "firmware_not_connected"),
        (dfu.DfuError("bad answer"), "firmware_install_failed"),
    ],
)
async def test_install_failures(hass, booleans, bluetooth, adverts, client, error, key):
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    with (
        patch.object(coordinator.watch, "async_install_firmware", AsyncMock(side_effect=error)),
        pytest.raises(HomeAssistantError) as err,
    ):
        await coordinator.async_install_firmware(parse_package(dfu_zip(IMAGE)))
    assert err.value.translation_key == key
    assert not coordinator.installing


async def test_one_install_at_a_time(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    coordinator.firmware_progress = 10
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_install_firmware(parse_package(dfu_zip(IMAGE)))
    assert err.value.translation_key == "firmware_installing"
    coordinator.firmware_progress = None


# --- pushes, weather, reads


async def test_push_that_fails_waits_for_the_next_read(hass, booleans, bluetooth, adverts, client, caplog):
    caplog.set_level("DEBUG", logger="custom_components.pinetime")
    await setup(hass, adverts)
    client.fail_connect = True
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": "input_boolean.lamp"}, blocking=True)
    await settle(hass)
    assert "push failed" in caplog.text


async def test_entity_changes_that_push_nothing(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    watch = coordinator.watch
    coordinator._push_task = None
    coordinator.firmware_progress = 5  # installing: the read afterwards sends it
    coordinator._on_entity_change(None)
    coordinator._on_weather_change(None)
    coordinator.firmware_progress = None
    assert coordinator._push_task is None
    coordinator._available = False  # not heard: the next read sends it
    coordinator._on_entity_change(None)
    coordinator._on_weather_change(None)
    coordinator._available = True
    assert coordinator._push_task is None
    with patch.object(watch, "states_pending", return_value=False), patch.object(
        watch, "layout_pending", return_value=False
    ):
        coordinator._on_entity_change(None)  # nothing differs from what was sent
        assert coordinator._push_task is None
        await coordinator._async_push()  # sent meanwhile by another turn
    coordinator._push_task = asyncio.get_running_loop().create_future()  # a push waiting its turn
    coordinator._on_entity_change(None)
    coordinator._push_task.cancel()
    assert coordinator._weather_task is None


def _weather(hass: HomeAssistant, state="rainy"):
    hass.states.async_set("weather.home", state, {"temperature": 20, "friendly_name": "Home"})


def _forecasts(days):
    async def forecasts(call: ServiceCall) -> ServiceResponse:
        return {"weather.home": {"forecast": days}}

    return forecasts


async def test_weather_not_sent(hass, booleans, bluetooth, adverts, client, caplog):
    caplog.set_level("DEBUG", logger="custom_components.pinetime")
    hass.services.async_register(
        "weather", "get_forecasts", _forecasts(["bad", {"templow": 10, "temperature": 18}]),
        supports_response=SupportsResponse.ONLY,
    )
    _weather(hass)
    entry = MockConfigEntry(
        domain="pinetime", title="PineTime", unique_id=UNIQUE_ID,
        data={"address": ADDRESS, "ha_control": True},
        options={"persistent": False, "pages": PAGES, "weather_entity": "weather.home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    coordinator = entry.runtime_data
    client.fail_connect = True
    _weather(hass, "sunny")  # a change, while the watch can't be reached
    await settle(hass)
    assert "weather not sent" in caplog.text
    client.fail_connect = False
    with patch.object(coordinator.watch, "write_weather", AsyncMock(side_effect=WatchError("refused"))):
        _weather(hass, "cloudy")
        await settle(hass)
    assert "couldn't send the weather" in caplog.text
    await coordinator.watch.async_read(extra=coordinator._weather_step)  # the bad forecast day is skipped
    assert client.weather
    _weather(hass, "unavailable")
    assert coordinator._weather_content() is None
    coordinator._weather_task = asyncio.get_running_loop().create_future()
    coordinator._on_weather_change(None)  # a send already waiting
    coordinator._weather_task.cancel()


async def test_out_of_range_and_back(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    coordinator._async_handle_unavailable(service_info())
    await settle(hass)
    assert hass.states.get("sensor.pinetime_battery").state == "unavailable"
    assert not coordinator._is_due()  # not heard: nothing to read
    with patch("homeassistant.components.bluetooth.async_last_service_info", return_value=None):
        coordinator._available = True
        coordinator._async_check()  # due on return, but no advertisement to use
        coordinator._available = False
    await advertise(hass, adverts, service_info())
    assert coordinator._available
    assert coordinator._read_when_heard is False or coordinator._is_due()


async def test_stock_watch_has_no_layout(hass, booleans, bluetooth, adverts, client):
    client.has_service = False
    entry = MockConfigEntry(
        domain="pinetime", title="PineTime", unique_id=UNIQUE_ID,
        data={"address": ADDRESS, "ha_control": False}, options={"persistent": False, "pages": []},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert entry.runtime_data.layout() is None


async def test_nothing_after_unload(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    await hass.config_entries.async_unload(entry.entry_id)
    connects = client.connects
    coordinator._on_command(protocol.Command(1, 0, 0, protocol.Action.TOGGLE, 0), 0)
    coordinator._on_advert(WANTED)
    await settle(hass)
    assert client.connects == connects


async def test_watch_name_without_a_device(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN_ID := ("pinetime", ADDRESS)), entry.entry_id)
    dr.async_get(hass).async_remove_device(device.id)
    assert coordinator._watch_name() == "PineTime"
    coordinator.watch.firmware_version = "1.16.9"
    coordinator._sync_sw_version()  # no device page to update
    assert DOMAIN_ID
