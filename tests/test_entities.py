"""Diagnostics, Find my watch when the watch can't be reached, the firmware
entity's refusals and the release look-up's errors."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.pinetime import releases as releasesmod
from custom_components.pinetime.diagnostics import async_get_config_entry_diagnostics
from custom_components.pinetime.releases import Release

from .conftest import settle, setup

UPDATE = "custom_components.pinetime.update"
ENTITY = "update.pinetime_firmware"
RELEASE = Release("1.16.1", "https://github.com/rgitha/InfiniTime/releases/tag/v1.16.1",
                  "https://example.com/pinetime-mcuboot-app-dfu-1.16.1.zip")


async def test_diagnostics_hide_the_address(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["entry"]["title"] == "**REDACTED**"
    assert data["entry"]["data"]["address"] == "**REDACTED**"
    assert data["firmware_version"] == "1.16.0"
    assert data["advertisement"]["rssi"] == -60
    assert data["layout_id_wanted"] is not None
    assert data["seconds_since_read"] is not None


async def test_diagnostics_before_anything_is_heard(hass, booleans, bluetooth, adverts, client):
    client.fail_connect = True
    entry = await setup(hass, adverts, pages=[])
    with patch("homeassistant.components.bluetooth.async_last_service_info", return_value=None):
        data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["advertisement"] is None
    assert data["info"] is None
    assert data["status"] is None


async def test_find_watch_when_unreachable(hass, booleans, bluetooth, adverts, client):
    await setup(hass, adverts)
    client.fail_connect = True
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.pinetime_find_watch"}, blocking=True
        )
    assert err.value.translation_key == "not_reachable"


async def _with_release(hass, adverts, releases_mock):
    releases_mock.return_value = RELEASE
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    return entry


async def test_install_with_no_release(hass, booleans, bluetooth, adverts, client):
    await setup(hass, adverts)
    entity = hass.data["entity_components"]["update"].get_entity(ENTITY)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_install(None, False)
    assert err.value.translation_key == "firmware_version_unavailable"


@pytest.mark.parametrize(
    ("download", "key"),
    [
        ({"side_effect": releasesmod.ReleaseError("no network")}, "firmware_download_failed"),
        ({"return_value": b"not a zip"}, "firmware_invalid"),
    ],
)
async def test_install_download_failures(hass, booleans, bluetooth, adverts, client, releases, download, key):
    entry = await _with_release(hass, adverts, releases)
    with patch(f"{UPDATE}.async_download", **download), pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    assert err.value.translation_key == key
    assert client.dfu.installed is None
    assert not entry.runtime_data.installing


async def test_failed_look_up_keeps_the_last_release(hass, booleans, bluetooth, adverts, client, releases):
    entry = await _with_release(hass, adverts, releases)
    releases.side_effect = releasesmod.ReleaseError("rate limited")
    hass.config_entries.async_update_entry(entry, options={**entry.options, "firmware": "infinitime"})
    await settle(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.0"  # cleared on the change
    releases.side_effect = None
    releases.return_value = RELEASE
    hass.config_entries.async_update_entry(entry, options={**entry.options, "firmware": "infinitime_ha"})
    await settle(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.1"


async def test_look_up_answered_after_another_choice_is_dropped(hass, booleans, bluetooth, adverts, client, releases):
    entry = await setup(hass, adverts)
    await settle(hass)
    started = asyncio.Event()
    answer = asyncio.Event()

    async def slow(_hass, source="infinitime_ha"):
        if source == "infinitime":
            started.set()
            await answer.wait()
            return Release("1.16.1", "u", "a", source)
        return Release("1.16.2", "u", "a", source, "1.16.1")

    releases.side_effect = slow
    hass.config_entries.async_update_entry(entry, options={**entry.options, "firmware": "infinitime"})
    await started.wait()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "firmware": "infinitime_ha"})
    for _ in range(10):
        await asyncio.sleep(0)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.2"
    answer.set()  # the stock look-up answers last
    await settle(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.2"


LATEST = releasesmod.latest_url("infinitime_ha")


async def test_unexpected_release_data(hass, aioclient_mock):
    aioclient_mock.get(LATEST, json={"html_url": "u", "assets": []})  # no tag
    with pytest.raises(releasesmod.ReleaseError, match="unexpected release data"):
        await releasesmod.async_latest_release(hass)


async def test_download_failure(hass, aioclient_mock):
    aioclient_mock.get(RELEASE.asset_url, exc=aiohttp.ClientError("reset"))
    with pytest.raises(releasesmod.ReleaseError, match="couldn't download"):
        await releasesmod.async_download(hass, RELEASE)


async def test_setup_waits_until_the_watch_is_heard(hass, booleans, bluetooth, adverts, client):
    from homeassistant.config_entries import ConfigEntryState

    from .conftest import make_entry

    entry = make_entry(hass)
    with patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=None):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_removal_offers_the_watch_again(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    with patch("homeassistant.components.bluetooth.async_rediscover_address") as rediscover:
        await hass.config_entries.async_remove(entry.entry_id)
    rediscover.assert_called_once_with(hass, "C7:2A:00:00:00:01")


async def test_opening_watch_firmware_updates_the_entity(hass, booleans, bluetooth, adverts, client, releases):
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.0"  # no release when it looked

    def latest(_hass, source="infinitime_ha"):
        return RELEASE if source == "infinitime_ha" else Release("1.16.1", "u", "a", source)

    releases.side_effect = latest
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "firmware"})
    hass.config_entries.options.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.attributes["latest_version"] == "1.16.1"  # the chosen source's release, not stock's
    assert state.attributes["release_url"] == RELEASE.url


async def test_update_entity_action_looks_again(hass, booleans, bluetooth, adverts, client, releases):
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "homeassistant", {})
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    releases.return_value = RELEASE
    await hass.services.async_call("homeassistant", "update_entity", {"entity_id": ENTITY}, blocking=True)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.1"



def _parse_off_the_loop(threads):
    import threading

    from custom_components.pinetime.aioinfinitime import parse_package

    def parse(data):
        threads.append(threading.current_thread() is threading.main_thread())
        return parse_package(data)

    return parse


async def test_release_install_unpacks_off_the_event_loop(hass, booleans, bluetooth, adverts, client, releases):
    import os

    from .conftest import dfu_zip

    await _with_release(hass, adverts, releases)
    on_loop: list[bool] = []
    with (
        patch(f"{UPDATE}.async_download", return_value=dfu_zip(os.urandom(600))),
        patch(f"{UPDATE}.parse_package", _parse_off_the_loop(on_loop)),
    ):
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    assert on_loop == [False]
    assert client.dfu.installed is not None


async def test_file_install_unpacks_off_the_event_loop(hass, booleans, bluetooth, adverts, client):
    import os

    from .conftest import dfu_zip
    from .test_firmware import uploaded

    entry = await setup(hass, adverts)
    on_loop: list[bool] = []
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "firmware"})
    with uploaded(dfu_zip(os.urandom(600))), patch(
        "custom_components.pinetime.config_flow.parse_package", _parse_off_the_loop(on_loop)
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"firmware": "infinitime_ha", "file": "6b1f1f0e-2d4a-4c1e-9b8e-0f5c2a7d3e41"}
        )
    await settle(hass)
    await hass.config_entries.options.async_configure(result["flow_id"])
    assert on_loop == [False]
    assert client.dfu.installed is not None
