"""Stock InfiniTime (basic mode) and the switch between modes, Status, the
battery guard, the clock, notifications, find my watch, weather and the
firmware choice."""
from __future__ import annotations

import os
import struct
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pinetime import releases
from custom_components.pinetime.aioinfinitime import dfu, protocol
from custom_components.pinetime.const import DOMAIN
from custom_components.pinetime.releases import Release

from .conftest import ADDRESS, PAGES, UNIQUE_ID, dfu_zip, settle

IMAGE = os.urandom(600)
FIRMWARE = "update.pinetime_firmware"


async def setup_entry(hass, *, ha_control=True, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PineTime",
        unique_id=UNIQUE_ID,
        data={"address": ADDRESS, "ha_control": ha_control},
        options=options if options is not None else {"persistent": False, "pages": PAGES},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    return entry


# --- stock InfiniTime and the switch


async def test_stock_infinitime_basic_mode(hass, booleans, bluetooth, adverts, client):
    client.has_service = False
    entry = await setup_entry(hass, ha_control=False)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("sensor.pinetime_battery").state == "80"
    assert hass.states.get("sensor.pinetime_steps_today").state == "1234"
    assert hass.states.get("notify.pinetime_watch_message") is not None
    assert hass.states.get("button.pinetime_find_watch") is not None
    assert hass.states.get("binary_sensor.pinetime_charging") is None
    assert client.writes == []  # no layout or States
    assert entry.data["ha_control"] is False


async def test_switch_to_full_mode_reloads_the_same_entry(hass, booleans, bluetooth, adverts, client):
    entry = await setup_entry(hass, ha_control=False)  # set up while stock
    assert hass.states.get("binary_sensor.pinetime_charging") is None
    await entry.runtime_data.async_user_read()  # the watch runs InfiniTime HA now
    await settle(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    await settle(hass)
    assert entry.data["ha_control"] is True
    assert entry.options["firmware"] == "infinitime_ha"  # updates follow the watch
    assert hass.states.get("binary_sensor.pinetime_charging") is not None
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_switch_to_stock_reloads_without_the_tiles(hass, booleans, bluetooth, adverts, client):
    client.has_service = False
    entry = await setup_entry(hass, ha_control=True)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    await settle(hass)
    assert entry.data["ha_control"] is False
    assert entry.options["firmware"] == "infinitime"  # updates follow the watch
    assert hass.states.get("binary_sensor.pinetime_charging") is None


# --- Status


async def test_status_sensors(hass, booleans, bluetooth, adverts, client):
    client.has_status = True
    flags = protocol.STATUS_CHARGING | protocol.STATUS_POWER_PRESENT | protocol.STATUS_ALARM_SET
    client.status = struct.pack("<BBHI", flags, 2, 4012, 3600)
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("binary_sensor.pinetime_charging").state == "on"
    assert hass.states.get("binary_sensor.pinetime_charger").state == "on"
    assert hass.states.get("binary_sensor.pinetime_firmware_validated").state == "off"
    assert hass.states.get("binary_sensor.pinetime_alarm_ringing").state == "off"
    # Battery voltage is off by default
    assert hass.states.get("sensor.pinetime_battery_voltage") is None
    registered = er.async_get(hass).async_get("sensor.pinetime_battery_voltage")
    assert registered is not None and registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entry.runtime_data.watch.status.battery_mv == 4012
    assert hass.states.get("sensor.pinetime_notifications").state == "sleep"
    alarm = datetime.fromisoformat(hass.states.get("sensor.pinetime_alarm_next").state)
    assert timedelta(minutes=59) < alarm - datetime.now(alarm.tzinfo) <= timedelta(hours=1)

    # A Status notification while linked
    entry.runtime_data.watch._on_notify(
        None, bytearray(struct.pack("<BBBHI", protocol.WatchCode.STATUS, protocol.STATUS_ALARM_RINGING, 0, 3900,
                                    protocol.NO_ALARM))
    )
    await settle(hass)
    assert hass.states.get("binary_sensor.pinetime_alarm_ringing").state == "on"
    assert hass.states.get("binary_sensor.pinetime_charging").state == "off"
    assert hass.states.get("sensor.pinetime_alarm_next").state == "unknown"


async def test_stale_services_cleared_and_sensors_kept(hass, booleans, bluetooth, adverts, client):
    """HA's saved services predate Status: battery and steps still show, the
    link closes and the next one clears the saved list and reads Status."""
    client.has_status = True
    client.stale_services = True
    entry = await setup_entry(hass)
    watch = entry.runtime_data.watch
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("sensor.pinetime_battery").state == "80"
    assert hass.states.get("sensor.pinetime_steps_today").state == "1234"
    assert hass.states.get("binary_sensor.pinetime_charging").state == "unknown"
    assert hass.states.get("binary_sensor.pinetime_connection_status").state == "on"
    assert watch.services_stale == "the Status reading wasn't found"
    assert watch.failed_status_reads == 1
    assert not client.is_connected

    connects = client.connects
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert client.cache_clears == 1
    assert client.connects == connects + 2  # once to clear, once afresh
    assert watch.services_stale is None
    assert watch.failed_status_reads == 0
    assert hass.states.get("binary_sensor.pinetime_charging").state == "off"


async def test_status_still_missing_is_not_cleared_again(hass, booleans, bluetooth, adverts, client):
    client.has_status = True
    client.stale_services = True
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    await entry.runtime_data.async_user_read()
    assert client.cache_clears == 1
    client.stale_services = True  # still missing for the same firmware
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert client.cache_clears == 1
    assert entry.runtime_data.watch.services_stale is None
    assert hass.states.get("sensor.pinetime_battery").state == "80"


async def test_firmware_change_clears_saved_services(hass, booleans, bluetooth, adverts, client):
    entry = await setup_entry(hass)
    watch = entry.runtime_data.watch
    await entry.runtime_data.async_user_read()
    client.firmware = "1.16.0.7"
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert watch.services_stale == "firmware changed from 1.16.0 to 1.16.0.7"
    await entry.runtime_data.async_user_read()
    assert client.cache_clears == 1
    assert watch.services_stale is None


async def test_status_unknown_on_older_firmware(hass, booleans, bluetooth, adverts, client):
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("binary_sensor.pinetime_charging").state == "unknown"


# --- battery guard


async def _install(hass, entry):
    package = dfu.parse_package(dfu_zip(IMAGE))
    await entry.runtime_data.async_install_firmware(package)


async def test_install_refused_on_low_battery(hass, booleans, bluetooth, adverts, client):
    client.battery = 15
    entry = await setup_entry(hass)
    with pytest.raises(HomeAssistantError) as err:
        await _install(hass, entry)
    assert err.value.translation_key == "firmware_battery_low"
    assert err.value.translation_placeholders == {"level": "15"}
    assert client.dfu.installed is None


async def test_install_on_low_battery_while_charging(hass, booleans, bluetooth, adverts, client):
    client.battery = 15
    client.has_status = True
    client.status = struct.pack("<BBHI", protocol.STATUS_CHARGING, 0, 3500, protocol.NO_ALARM)
    entry = await setup_entry(hass)
    with patch("custom_components.pinetime.coordinator.persistent_notification.async_create"):
        await _install(hass, entry)
    assert client.dfu.installed == IMAGE


async def test_install_on_stock_low_battery_refused(hass, booleans, bluetooth, adverts, client):
    client.has_service = False
    client.battery = 19
    entry = await setup_entry(hass, ha_control=False)
    with pytest.raises(HomeAssistantError):
        await _install(hass, entry)


async def test_install_from_stock_uses_20_byte_packets(hass, booleans, bluetooth, adverts, client):
    client.has_service = False
    entry = await setup_entry(hass, ha_control=False)
    with patch("custom_components.pinetime.coordinator.persistent_notification.async_create"):
        await _install(hass, entry)
    assert client.dfu.installed == IMAGE
    assert max(client.dfu.packet_sizes) == 20


# --- the clock


def _local() -> datetime:
    return dt_util.now().replace(tzinfo=None)


async def test_clock_set_when_off(hass, booleans, bluetooth, adverts, client):
    client.clock = _local().replace(microsecond=0) - timedelta(minutes=5)
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert len(client.time_writes) == 1
    assert abs((client.clock - _local()).total_seconds()) < 5  # Home Assistant's local time


async def test_clock_left_alone_when_close(hass, booleans, bluetooth, adverts, client):
    client.clock = None  # follows Home Assistant's clock
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert client.time_writes == []


async def test_time_zone_set_when_it_differs(hass, booleans, bluetooth, adverts, client):
    await hass.config.async_set_time_zone("Asia/Kolkata")
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert client.zone_writes == [bytes([22, 0])]  # +5:30, no daylight saving
    client.zone_writes.clear()
    await entry.runtime_data.watch.async_disconnect()
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert client.zone_writes == []


# --- notifications and find my watch


async def test_notification(hass, booleans, bluetooth, adverts, client):
    await setup_entry(hass)
    await hass.services.async_call(
        "notify", "send_message",
        {"entity_id": "notify.pinetime_watch_message", "title": "Door", "message": "The front door is open"},
        blocking=True,
    )
    await settle(hass)
    assert client.alerts == [bytes([0, 1, 0]) + b"Door\0The front door is open"]


async def test_find_watch(hass, booleans, bluetooth, adverts, client):
    await setup_entry(hass)
    await hass.services.async_call("button", "press", {"entity_id": "button.pinetime_find_watch"}, blocking=True)
    await settle(hass)
    assert client.alert_levels == [bytes([2])]


async def test_notification_when_unreachable(hass, booleans, bluetooth, adverts, client):
    await setup_entry(hass)
    client.fail_connect = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "notify", "send_message", {"entity_id": "notify.pinetime_watch_message", "message": "Hi"}, blocking=True
        )


# --- weather


async def test_weather_sent_with_reads(hass, booleans, bluetooth, adverts, client):
    hass.states.async_set(
        "weather.home", "rainy", {"temperature": 68, "temperature_unit": "°F", "friendly_name": "Home"}
    )

    async def forecasts(call) -> ServiceResponse:
        return {"weather.home": {"forecast": [
            {"templow": 50, "temperature": 70, "condition": "sunny"},
            {"templow": 52, "temperature": 72, "condition": "cloudy"},
        ]}}

    hass.services.async_register("weather", "get_forecasts", forecasts, supports_response=SupportsResponse.ONLY)
    entry = await setup_entry(
        hass, options={"persistent": False, "pages": [], "weather_entity": "weather.home"}
    )
    await entry.runtime_data.async_user_read()
    await settle(hass)
    coordinator = entry.runtime_data
    await coordinator.watch.async_read(extra=coordinator._weather_step)
    await settle(hass)
    assert len(client.weather) == 2
    current, forecast = client.weather
    assert current[0] == 0 and current[1] == 1 and len(current) == 53
    assert struct.unpack_from("<h", current, 10)[0] == 2000  # 68 °F is 20.00 °C
    assert current[16:20] == b"Home"
    assert current[48] == protocol.WeatherIcon.RAIN
    assert forecast[0] == 1 and forecast[10] == 2
    # Unchanged: not sent again within the hour
    await coordinator.watch.async_read(extra=coordinator._weather_step)
    assert len(client.weather) == 2
    # Changed: sent at once
    hass.states.async_set(
        "weather.home", "sunny", {"temperature": 70, "temperature_unit": "°F", "friendly_name": "Home"}
    )
    await settle(hass)
    assert len(client.weather) == 4


async def test_weather_resent_when_the_watch_has_none(hass, booleans, bluetooth, adverts, client):
    """A watch that restarted reports no weather in its status: it gets the
    weather again on the next read, though nothing changed, and only once."""
    client.has_status = True
    hass.states.async_set(
        "weather.home", "rainy", {"temperature": 20, "temperature_unit": "°C", "friendly_name": "Home"}
    )
    entry = await setup_entry(
        hass, options={"persistent": False, "pages": [], "weather_entity": "weather.home"}
    )
    coordinator = entry.runtime_data
    await coordinator.watch.async_read(extra=coordinator._weather_step)
    await settle(hass)
    sent = len(client.weather)
    assert sent >= 1
    await coordinator.watch.async_read(extra=coordinator._weather_step)
    await settle(hass)
    assert len(client.weather) == sent  # it has the weather: not sent again
    client.status = struct.pack(
        "<BBHI", protocol.STATUS_VALIDATED | protocol.STATUS_NO_WEATHER, 0, 3900, protocol.NO_ALARM
    )
    await coordinator.watch.async_read(extra=coordinator._weather_step)
    await settle(hass)
    assert len(client.weather) == 2 * sent  # restarted: sent again, once
    await coordinator.watch.async_read(extra=coordinator._weather_step)
    await settle(hass)
    assert len(client.weather) == 3 * sent  # a new status still says none: sent again


# --- firmware choice


def _latest(fork: Release | None, stock: Release | None):
    async def latest(_hass, source="infinitime_ha"):
        return fork if source == "infinitime_ha" else stock

    return latest


async def test_firmware_choice_offers_stock_even_when_older(hass, booleans, bluetooth, adverts, client, releases):
    releases.side_effect = _latest(None, Release("1.16.0", "u", "a", "infinitime"))
    client.firmware = "1.16.2"
    entry = await setup_entry(
        hass, options={"persistent": False, "pages": [], "firmware": "infinitime"}
    )
    await entry.runtime_data.async_user_read()
    await settle(hass)
    state = hass.states.get(FIRMWARE)
    assert state.state == "on"
    assert state.attributes["title"] == "Stock InfiniTime"
    assert "Switches to InfiniTime and removes HA Control" in state.attributes["release_summary"]


async def test_firmware_choice_same_kind_compares_versions(hass, booleans, bluetooth, adverts, client, releases):
    releases.side_effect = _latest(Release("1.16.2", "u", "a", "infinitime_ha", "1.16.1+"), None)
    client.firmware = "1.16.2"
    entry = await setup_entry(hass)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    state = hass.states.get(FIRMWARE)
    assert state.state == "off"
    assert state.attributes["title"] == "InfiniTime HA"
    assert state.attributes["release_summary"].startswith("InfiniTime HA 1.16.2 (based on InfiniTime 1.16.1+).")


async def test_stock_watch_offered_infinitime_ha(hass, booleans, bluetooth, adverts, client, releases):
    releases.side_effect = _latest(Release("1.16.2", "u", "a", "infinitime_ha", "1.16.1+"), None)
    client.has_service = False
    client.firmware = "1.16.1"
    entry = await setup_entry(hass, ha_control=False)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    state = hass.states.get(FIRMWARE)
    assert state.state == "on"
    assert "Switches to InfiniTime HA" in state.attributes["release_summary"]


def test_release_base_parsed():
    assert releases.parse_base("Based on InfiniTime 1.16.1+\n\nChanges...") == "1.16.1+"
    assert releases.parse_base("based on infinitime v1.16.1") == "1.16.1"
    assert releases.parse_base("nothing") is None


# --- protocol


def test_decode_status():
    status = protocol.decode_status(struct.pack("<BBHI", 0x1F, 1, 3700, 60))
    assert status == protocol.Status(True, True, True, True, "off", 3700, 60)
    assert protocol.decode_status(struct.pack("<BBHI", 0, 0, 0, protocol.NO_ALARM)).seconds_to_alarm is None
    assert protocol.decode_status(b"\x00") is None


def test_notification_cut_to_what_the_watch_keeps():
    data = protocol.encode_notification("Title", "é" * 200)
    assert len(data) - 3 <= protocol.MAX_NOTIFICATION_BYTES - 1
    data[3:].decode()  # no character cut in half


def test_local_time_encoding():
    assert protocol.encode_local_time(19800, 0) == bytes([22, 0])
    assert protocol.encode_local_time(7200, 3600) == bytes([4, 4])  # CEST: +1 h standard, +1 h daylight


def test_current_time_round_trip():
    now = datetime(2026, 12, 21, 3, 4, 5)  # noqa: DTZ001 - the watch keeps local time
    assert protocol.decode_current_time(protocol.encode_current_time(now)) == now
