"""Firmware: the version on the device page, the latest release, installs
from the release or from an uploaded file."""
import asyncio
import os
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from custom_components.pinetime import releases
from custom_components.pinetime.aioinfinitime import dfu
from custom_components.pinetime.aioinfinitime import watch as watchmod
from custom_components.pinetime.const import DOMAIN
from custom_components.pinetime.releases import Release

from .conftest import ADDRESS, dfu_zip, settle, setup

ENTITY = "update.pinetime_firmware"
FILE_ID = "6b1f1f0e-2d4a-4c1e-9b8e-0f5c2a7d3e41"
IMAGE = os.urandom(600)
COORD = "custom_components.pinetime.coordinator"
RELEASE = Release("1.16.1", "https://github.com/rgitha/InfiniTime/releases/tag/v1.16.1",
                  "https://github.com/rgitha/InfiniTime/releases/download/v1.16.1/pinetime-mcuboot-app-dfu-1.16.1.zip")


def sw_version(hass: HomeAssistant) -> str | None:
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, ADDRESS), entry.entry_id).sw_version


async def test_version_on_device_page_and_no_release(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert sw_version(hass) == "1.16.0"
    state = hass.states.get(ENTITY)
    assert state.attributes["installed_version"] == "1.16.0"
    assert state.attributes["latest_version"] == "1.16.0"  # no release yet: the installed one
    assert state.state == "off"


async def test_install_the_latest_release(hass, booleans, bluetooth, adverts, client, releases):
    releases.return_value = RELEASE
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    state = hass.states.get(ENTITY)
    assert state.state == "on"
    assert state.attributes["latest_version"] == "1.16.1"
    assert state.attributes["release_url"] == RELEASE.url

    seen: list[int | None] = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: e.data["entity_id"] == ENTITY and seen.append(e.data["new_state"].attributes.get("update_percentage")),
    )
    with (
        patch("custom_components.pinetime.update.async_download", return_value=dfu_zip(IMAGE)) as download,
        patch(f"{COORD}.persistent_notification.async_create") as notification,
    ):
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    download.assert_awaited_once()
    assert client.dfu.installed == IMAGE
    assert not client.is_connected  # the watch restarted
    await hass.async_block_till_done()  # the last state change's event
    assert 0 in seen and 100 in seen and seen[-1] is None
    assert notification.call_args.kwargs["title"] == "Validate the new firmware on the watch"

    await entry.runtime_data.async_user_read()  # the next read brings the new version
    await settle(hass)
    assert sw_version(hass) == "1.16.1"
    assert hass.states.get(ENTITY).state == "off"


async def test_install_refused_when_updates_are_off(hass, booleans, bluetooth, adverts, client, releases):
    releases.return_value = RELEASE
    client.dfu.disabled = True
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    with (
        patch("custom_components.pinetime.update.async_download", return_value=dfu_zip(IMAGE)),
        pytest.raises(HomeAssistantError) as err,
    ):
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    assert err.value.translation_key == "firmware_updates_off"
    assert not entry.runtime_data.installing
    assert hass.states.get(ENTITY).attributes["in_progress"] is False


async def _file_install(hass, entry, data: bytes, **settings):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "firmware"})
    assert result["step_id"] == "firmware"
    settings.setdefault("firmware", entry.options.get("firmware", "infinitime_ha"))
    with patch("custom_components.pinetime.config_flow._read_upload", return_value=data):
        return await hass.config_entries.options.async_configure(
            result["flow_id"], {"file": FILE_ID, **settings}
        )


def _defaults(result) -> dict:
    """Each field's default or suggested value."""
    values = {}
    for key in result["data_schema"].schema:
        if (key.description or {}).get("suggested_value") is not None:
            values[str(key)] = key.description["suggested_value"]
        elif callable(getattr(key, "default", None)) and key.default() is not None:
            values[str(key)] = key.default()
    return values


async def test_file_install_with_its_own_window_and_interval(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    result = await _file_install(hass, entry, dfu_zip(IMAGE), receipt_every=3, interval=14)
    await settle(hass)
    await hass.config_entries.options.async_configure(result["flow_id"])
    assert client.dfu.installed == IMAGE
    assert client.dfu.every == 3
    assert client.conn_params == [(14, 14, 0, 400)]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "firmware"})
    assert _defaults(result) == {"firmware": "infinitime_ha", "receipt_every": 3, "interval": 14}  # offered again
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_file_install_defaults(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "firmware"})
    assert _defaults(result) == {"firmware": "infinitime_ha", "interval": 13}  # the window is automatic
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_install_from_a_file(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    before = dict(entry.options)
    result = await _file_install(hass, entry, b"not a zip")
    assert result["errors"] == {"file": "invalid_firmware"}
    assert "isn't an InfiniTime DFU zip" in result["description_placeholders"]["reason"]

    progress: list[float] = []
    hass.bus.async_listen("data_entry_flow_progress_update", lambda e: progress.append(e.data["progress"]))
    result = await _file_install(hass, entry, dfu_zip(IMAGE))
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "installing"
    flow_id = result["flow_id"]
    await settle(hass)
    assert client.dfu.installed == IMAGE
    assert progress[0] == 0 and progress[-1] == 1
    result = await hass.config_entries.options.async_configure(flow_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "firmware_installed"
    assert dict(entry.options) == before  # Configure saved nothing


async def test_file_install_shows_its_error(hass, booleans, bluetooth, adverts, client):
    client.dfu.disabled = True
    entry = await setup(hass, adverts)
    with patch(f"{COORD}.persistent_notification.async_create") as notification:
        result = await _file_install(hass, entry, dfu_zip(IMAGE))
        await settle(hass)
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["reason"] == "firmware_failed"
    assert "Over-the-air" in result["description_placeholders"]["reason"]
    assert notification.call_args.kwargs["title"] == "PineTime: firmware not installed"


async def test_closing_the_dialog_cancels_the_install(hass, booleans, bluetooth, adverts, client, monkeypatch):
    monkeypatch.setattr(dfu, "RESET_WAIT", 0.3)
    entry = await setup(hass, adverts)
    client.dfu.receipt_delay = 0.05  # a slow link
    result = await _file_install(hass, entry, dfu_zip(IMAGE))
    while client.dfu.state != "data" or not entry.runtime_data.firmware_progress:
        await asyncio.sleep(0.01)
    hass.config_entries.options.async_abort(result["flow_id"])  # the dialog is closed mid-transfer
    await settle(hass)
    assert client.dfu.installed is None  # the watch keeps its firmware
    assert client.dfu.state != "idle"  # it was cancelled mid-transfer
    assert not entry.runtime_data.installing

    # The next install waits for the watch to drop the unfinished update, then goes through.
    client.dfu.reset()  # what the watch's 10 s timer does
    client.dfu.receipt_delay = 0.0
    loop = hass.loop
    started = loop.time()
    result = await _file_install(hass, entry, dfu_zip(IMAGE))
    await settle(hass)
    while entry.runtime_data.installing:
        await asyncio.sleep(0.05)
    await settle(hass)
    assert client.dfu.installed == IMAGE
    assert loop.time() - started >= 0.2


async def test_refused_interval_doesnt_stop_a_file_install(hass, booleans, bluetooth, adverts, client):
    client.refuse_params = True
    entry = await setup(hass, adverts)
    result = await _file_install(hass, entry, dfu_zip(IMAGE), interval=24)
    await settle(hass)
    result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["reason"] == "firmware_installed"
    assert client.dfu.installed == IMAGE


async def test_install_asks_for_a_short_interval(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    await entry.runtime_data.watch.async_install_firmware(
        dfu.parse_package(dfu_zip(IMAGE)), lambda sent, total: None
    )
    await settle(hass)
    assert client.conn_params == [(13, 13, 0, 400)]  # 16.25 ms, 4 s supervision timeout
    assert client.dfu.installed == IMAGE


async def test_refused_interval_is_logged_and_the_install_goes_on(hass, booleans, bluetooth, adverts, client, caplog):
    caplog.set_level("DEBUG", logger="custom_components.pinetime")
    client.refuse_params = True
    entry = await setup(hass, adverts)
    await entry.runtime_data.watch.async_install_firmware(
        dfu.parse_package(dfu_zip(IMAGE)), lambda sent, total: None
    )
    await settle(hass)
    assert client.dfu.installed == IMAGE
    assert "connection interval 13 refused; the install goes on" in caplog.text
    assert not [r for r in caplog.records if "interval" in r.getMessage() and r.levelname != "DEBUG"]


async def test_install_gets_longer_to_connect(hass, booleans, bluetooth, adverts, client, releases):
    releases.return_value = RELEASE
    entry = await setup(hass, adverts)
    calls = []
    real = entry.runtime_data.watch.async_run

    async def run(purpose, func, *, user, **kwargs):
        calls.append((purpose, kwargs.get("timeout")))
        return await real(purpose, func, user=user, **kwargs)

    entry.runtime_data.watch.async_run = run
    with patch("custom_components.pinetime.update.async_download", return_value=dfu_zip(IMAGE)):
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    assert ("firmware install", watchmod.INSTALL_CONNECT_TIMEOUT) in calls
    assert watchmod.INSTALL_CONNECT_TIMEOUT == 25


# ------------------------------------------------------------ releases.py
LATEST = releases.latest_url("infinitime_ha")


async def test_latest_release(hass, aioclient_mock):
    aioclient_mock.get(LATEST, json={
        "tag_name": "v1.16.1",
        "html_url": RELEASE.url,
        "assets": [
            {"name": "infinitime-resources-1.16.1.zip", "browser_download_url": "x"},
            {"name": "pinetime-mcuboot-app-dfu-1.16.1.zip", "browser_download_url": RELEASE.asset_url},
        ],
    })
    assert await releases.async_latest_release(hass) == RELEASE


async def test_no_release_or_no_dfu_zip(hass, aioclient_mock):
    aioclient_mock.get(LATEST, status=404)
    assert await releases.async_latest_release(hass) is None
    aioclient_mock.clear_requests()
    aioclient_mock.get(LATEST, json={"tag_name": "v1", "html_url": "u", "assets": []})
    assert await releases.async_latest_release(hass) is None


async def test_release_lookup_failure(hass, aioclient_mock):
    aioclient_mock.get(LATEST, status=500)
    with pytest.raises(releases.ReleaseError):
        await releases.async_latest_release(hass)


async def test_download(hass, aioclient_mock):
    aioclient_mock.get(RELEASE.asset_url, content=b"zip")
    assert await releases.async_download(hass, RELEASE) == b"zip"
    aioclient_mock.clear_requests()
    aioclient_mock.get(RELEASE.asset_url, content=bytes(releases.MAX_DOWNLOAD + 1))
    with pytest.raises(releases.ReleaseError, match="too big"):
        await releases.async_download(hass, RELEASE)


async def test_large_packets_when_the_watch_takes_them(hass, booleans, bluetooth, adverts, client, caplog):
    caplog.set_level("DEBUG", logger="custom_components.pinetime")
    client.large_dfu = True
    client.watch_mtu = 247
    client.mtu_size = 256
    entry = await setup(hass, adverts)
    image = os.urandom(5000)
    await entry.runtime_data.watch.async_install_firmware(dfu.parse_package(dfu_zip(image)), lambda s, t: None)
    await settle(hass)
    assert client.dfu.installed == image
    assert max(client.dfu.packet_sizes) == 244  # the smaller MTU (the watch's 247) minus 3
    assert client.dfu.every == 4
    assert "ATT MTU 247 on the watch, 256 in Home Assistant; large packets taken" in caplog.text


@pytest.mark.parametrize(
    ("large_dfu", "mtu_size"),
    [(None, 256), (False, 256), (True, 23)],
    ids=["older firmware", "flag off", "link at 23"],
)
async def test_20_byte_packets_otherwise(hass, booleans, bluetooth, adverts, client, large_dfu, mtu_size):
    client.large_dfu = large_dfu
    client.mtu_size = mtu_size
    entry = await setup(hass, adverts)
    await entry.runtime_data.watch.async_install_firmware(dfu.parse_package(dfu_zip(IMAGE)), lambda s, t: None)
    await settle(hass)
    assert client.dfu.installed == IMAGE
    assert max(client.dfu.packet_sizes) == 20
    assert client.dfu.every == 8


async def test_lost_pieces_retry_with_a_smaller_window(hass, booleans, bluetooth, adverts, client, monkeypatch, caplog):
    monkeypatch.setattr(dfu, "RESET_WAIT", 0.05)
    client.large_dfu = True
    client.dfu.lose_packet_at = 3
    client.dfu.lose_times = 2  # lost on the first two tries
    entry = await setup(hass, adverts)
    image = os.urandom(5000)
    await entry.runtime_data.watch.async_install_firmware(dfu.parse_package(dfu_zip(image)), lambda s, t: None)
    await settle(hass)
    assert client.dfu.installed == image
    assert client.dfu.receipt_windows == [4, 3, 2]
    assert "try 1 of 3 lost pieces with a receipt window of 4" in caplog.text
    assert "went through on try 3 with a receipt window of 2" in caplog.text


async def test_lost_pieces_on_every_try_fail_clearly(hass, booleans, bluetooth, adverts, client, monkeypatch):
    monkeypatch.setattr(dfu, "RESET_WAIT", 0.05)
    client.dfu.lose_packet_at = 3  # every try (20-byte pieces)
    entry = await setup(hass, adverts)
    with pytest.raises(dfu.PiecesLost, match=r"lost on all 3 tries \(receipt windows 8, 6, 4\)"):
        await entry.runtime_data.watch.async_install_firmware(dfu.parse_package(dfu_zip(IMAGE)), lambda s, t: None)
    await settle(hass)
    assert client.dfu.installed is None


async def test_install_dialog_shows_the_retry(hass, booleans, bluetooth, adverts, client, monkeypatch):
    """The dialog's text follows the install: sending, a wait after lost
    writes, then the next try; the update source picked with the file is
    saved once it ends."""
    from custom_components.pinetime.config_flow import InfiniTimeOptionsFlow

    monkeypatch.setattr(dfu, "RESET_WAIT", 0.3)
    client.dfu.lose_packet_at = 3
    client.dfu.lose_times = 1
    entry = await setup(hass, adverts)
    shown: list[tuple[str, dict]] = []
    real = InfiniTimeOptionsFlow.async_show_progress

    def record(self, **kwargs):
        shown.append((kwargs["progress_action"], kwargs["description_placeholders"]))
        return real(self, **kwargs)

    monkeypatch.setattr(InfiniTimeOptionsFlow, "async_show_progress", record)
    result = await _file_install(hass, entry, dfu_zip(IMAGE), firmware="infinitime")
    while entry.runtime_data.installing:
        await asyncio.sleep(0.05)
    await settle(hass)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(result["flow_id"])
    actions = [action for action, _ in shown]
    assert actions[0] == "installing"
    assert "waiting" in actions and "retrying" in actions
    assert actions.index("waiting") < actions.index("retrying")
    assert shown[actions.index("waiting")][1]["try"] == "1"
    assert shown[actions.index("retrying")][1]["try"] == "2"
    assert result["reason"] == "firmware_installed"
    assert client.dfu.installed == IMAGE
    assert entry.options["firmware"] == "infinitime"


async def test_firmware_source_change_doesnt_reload(hass, booleans, bluetooth, adverts, client, releases):
    def latest(_hass, source="infinitime_ha"):
        if source == "infinitime_ha":
            return Release("1.16.2", "u", "a", source, "1.16.1+")
        return Release("1.16.1", "u", "a", source)

    releases.side_effect = latest
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    await settle(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "1.16.2"
    hass.config_entries.async_update_entry(entry, options={**entry.options, "firmware": "infinitime"})
    await settle(hass)
    assert entry.runtime_data is coordinator  # not reloaded
    state = hass.states.get(ENTITY)
    assert state.attributes["title"] == "Stock InfiniTime"
    assert state.attributes["latest_version"] == "1.16.1"
    hass.config_entries.async_update_entry(entry, options={**entry.options, "persistent": True})
    await settle(hass)
    assert entry.runtime_data is not coordinator  # other settings still reload


async def test_file_install_while_another_runs(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    entry.runtime_data.firmware_progress = 40
    result = await _file_install(hass, entry, dfu_zip(IMAGE))
    assert result["errors"] == {"base": "installing"}
    assert client.dfu.installed is None
    entry.runtime_data.firmware_progress = None
    hass.config_entries.options.async_abort(result["flow_id"])
