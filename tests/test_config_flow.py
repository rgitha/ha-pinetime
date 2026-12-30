"""Config and options flows: finding the watch, Stay connected, the pages."""
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType

from custom_components.pinetime.aioinfinitime import protocol
from custom_components.pinetime.const import DOMAIN

from .conftest import ADDRESS, UNIQUE_ID, make_entry, service_info

CF = "custom_components.pinetime.config_flow"
STRINGS = json.loads(
    (Path(__file__).parents[1] / "custom_components/pinetime/strings.json").read_text()
)
STOCK = service_info(address="C7:2A:00:00:00:02", manufacturer_data={})


def no_setup():
    return patch("custom_components.pinetime.async_setup_entry", return_value=True)


def heard(*infos):
    return patch(f"{CF}.async_discovered_service_info", return_value=list(infos))


def last(info):
    return patch(f"{CF}.async_last_service_info", return_value=info)


def options(result, field):
    for key, selector in result["data_schema"].schema.items():
        if str(key) == field:
            return [o["value"] for o in selector.config["options"]]
    return None


def fields(result):
    return [str(k) for k in result["data_schema"].schema]


def assert_placeholders(result, section="config"):
    step = STRINGS[section]["step"][result["step_id"]]
    needed = set(re.findall(r"{(\w+)}", step.get("title", "") + step.get("description", "")))
    assert needed <= set(result["description_placeholders"] or {})


async def submit(hass, result, data):
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


def test_translations_match_strings():
    en = json.loads(
        (Path(__file__).parents[1] / "custom_components/pinetime/translations/en.json").read_text()
    )
    assert en == STRINGS


def test_dialog_text():
    """HA shows no helper text for an object selector field, so the page limits are in
    the Buttons step description, and the Add page dialog names the limit once."""
    steps = STRINGS["options"]["step"]
    assert set(steps["init"]["menu_option_descriptions"]) == set(steps["init"]["menu_options"])
    buttons = steps["buttons"]
    assert "data_description" not in buttons
    assert buttons["data"]["pages"] == "Buttons pages"
    assert "up to 8 button pages" in buttons["description"]
    assert "4 entity buttons" in buttons["description"]
    entities = STRINGS["selector"]["pages"]["fields"]["entities"]
    assert entities == {"name": "Entity buttons (up to 4)"}
    firmware = steps["firmware"]["description"]
    assert firmware.endswith("Current watch firmware: {current}.")
    assert "To install a file" not in firmware


async def test_user_picks_a_found_watch(hass, client):
    info = service_info()
    with heard(info, STOCK):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert result["step_id"] == "user"
    assert sorted(options(result, "device")) == sorted([UNIQUE_ID, "c7:2a:00:00:00:02", "other"])  # stock too
    assert_placeholders(result)
    with heard(info):
        result = await submit(hass, result, {"device": UNIQUE_ID})
    assert result["step_id"] == "settings"
    assert_placeholders(result)
    with last(info), no_setup():
        result = await submit(hass, result, {"persistent": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "PineTime"
    assert result["data"] == {"address": ADDRESS, "ha_control": True}
    assert result["options"] == {"persistent": True, "pages": []}
    assert result["result"].unique_id == UNIQUE_ID
    assert client.connects == 1 and not client.is_connected  # checked, then closed


async def test_user_with_no_watch_found_asks_for_an_address(hass, client):
    with heard():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert fields(result) == ["address"]
    assert "No watches" in result["description_placeholders"]["ignored_note"]
    with heard():
        bad = await submit(hass, result, {"address": "nonsense"})
    assert bad["errors"] == {"address": "invalid_address"}
    with heard(), last(None):
        missing = await submit(hass, bad, {"address": ADDRESS.lower()})
    assert missing["errors"] == {"address": "not_found"}
    with heard(), last(service_info()):
        result = await submit(hass, missing, {"address": ADDRESS.lower()})
    assert result["step_id"] == "settings"


async def test_stock_infinitime_is_set_up_in_basic_mode(hass, client):
    client.has_service = False
    with heard(), last(STOCK), no_setup():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await submit(hass, result, {"address": STOCK.address})
        result = await submit(hass, result, {"persistent": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"address": STOCK.address, "ha_control": False}


async def test_other_ha_control_version_is_refused_at_the_check(hass, client):
    client.version = protocol.PROTOCOL_VERSION + 1
    with heard(), last(service_info()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await submit(hass, result, {"address": ADDRESS})
        result = await submit(hass, result, {"persistent": False})
    assert result["errors"] == {"base": "not_supported"}


async def test_cannot_connect_keeps_the_choice(hass, client):
    client.fail_connect = True
    info = service_info()
    with heard(info):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await submit(hass, result, {"device": UNIQUE_ID})
    with last(info):
        result = await submit(hass, result, {"persistent": True})
    assert result["errors"] == {"base": "cannot_connect"}
    defaults = {str(k): k.default() for k in result["data_schema"].schema if k.default is not vol.UNDEFINED}
    assert defaults == {"persistent": True}
    client.fail_connect = False
    with last(info), no_setup():
        result = await submit(hass, result, {"persistent": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_bluetooth_discovery(hass, client):
    info = service_info()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=info
    )
    assert result["step_id"] == "settings"
    with last(info), no_setup():
        result = await submit(hass, result, {"persistent": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_bluetooth_discovery_card_shows_pinetime_without_the_address(hass):
    """With no name in the advertisement, Home Assistant gives the address as
    the name: the discovery card still reads PineTime."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=service_info(name=ADDRESS),
    )
    flow = hass.config_entries.flow.async_get(result["flow_id"])
    assert flow["context"]["title_placeholders"] == {"name": "PineTime Watch (00:01)"}
    assert result["description_placeholders"]["device"] == f"PineTime ({ADDRESS})"


async def test_bluetooth_discovery_of_stock_infinitime(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=STOCK
    )
    assert result["step_id"] == "settings"


async def test_bluetooth_discovery_of_another_device_aborts(hass):
    other = service_info(address="C7:2A:00:00:00:03", manufacturer_data={}, name="Something")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=other
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_bluetooth_discovery_of_added_watch_aborts(hass):
    make_entry(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=service_info()
    )
    assert result["reason"] == "already_configured"


# --- Configure

PAGE = {"name": "Living room", "entities": ["light.lamp", "switch.fan"]}


async def _open(hass, entry, step):
    """Configure, then one entry of its menu."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
    assert result["step_id"] == step
    assert_placeholders(result, "options")
    return result


async def _configure(hass, entry, step, data):
    with no_setup():
        result = await _open(hass, entry, step)
        return await hass.config_entries.options.async_configure(result["flow_id"], data)


async def test_menu_has_buttons_only_with_infinitime_ha(hass):
    entry = make_entry(hass)
    with no_setup():
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["menu_options"] == ["buttons", "weather", "connection", "firmware"]
        hass.config_entries.options.async_abort(result["flow_id"])
    hass.config_entries.async_update_entry(entry, data={**entry.data, "ha_control": False})
    with no_setup():
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["menu_options"] == ["weather", "connection", "firmware"]
        hass.config_entries.options.async_abort(result["flow_id"])


async def test_options_save_pages(hass):
    entry = make_entry(hass, {"persistent": True, "pages": []})
    result = await _configure(hass, entry, "buttons", {"pages": [PAGE, {**PAGE, "name": "  Bed  "}]})
    assert result["type"] is FlowResultType.MENU  # saved, back to the menu
    saved = {**PAGE, "show_areas": False}
    assert entry.options == {"persistent": True, "pages": [saved, {**saved, "name": "Bed"}]}


async def test_options_weather_and_connection_each_save_alone(hass):
    entry = make_entry(hass, {"persistent": False, "pages": [PAGE]})
    await _configure(hass, entry, "weather", {"weather_entity": "weather.home"})
    assert entry.options == {"persistent": False, "pages": [PAGE], "weather_entity": "weather.home"}
    await _configure(hass, entry, "connection", {"persistent": True})
    assert entry.options == {"persistent": True, "pages": [PAGE], "weather_entity": "weather.home"}
    await _configure(hass, entry, "weather", {})
    assert entry.options == {"persistent": True, "pages": [PAGE]}


async def test_options_firmware_source(hass, releases):
    from custom_components.pinetime.releases import Release

    def latest(_hass, source="infinitime_ha"):
        if source == "infinitime_ha":
            return Release("1.16.2", "u", "a", source, "1.16.1+")
        return Release("1.16.1", "u", "a", source)

    releases.side_effect = latest
    entry = make_entry(hass, {"persistent": False, "pages": [PAGE]})
    with no_setup():
        result = await _open(hass, entry, "firmware")
        assert result["description_placeholders"]["current"] == "InfiniTime HA (version not read yet)"
        defaults = {str(k): k.default() for k in result["data_schema"].schema if callable(getattr(k, "default", None))}
        assert defaults["firmware"] == "infinitime_ha"  # what's on the watch
        schema = result["data_schema"].schema
        key = next(k for k in schema if str(k) == "firmware")
        labels = {o["value"]: o["label"] for o in schema[key].config["options"]}
        assert labels == {
            "infinitime_ha": "InfiniTime HA (1.16.2 based on InfiniTime 1.16.1+)",
            "infinitime": "Stock InfiniTime (1.16.1)",
        }
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"firmware": "infinitime"})
        assert result["type"] is FlowResultType.MENU
        assert entry.options == {"persistent": False, "pages": [PAGE], "firmware": "infinitime"}
        result = await _open(hass, entry, "firmware")
        defaults = {str(k): k.default() for k in result["data_schema"].schema if callable(getattr(k, "default", None))}
        assert defaults["firmware"] == "infinitime"  # the saved choice


@pytest.mark.parametrize(
    ("pages", "error"),
    [
        ([PAGE] * 9, "too_many_pages"),
        ([{"name": "A", "entities": ["light.a", "light.b", "light.c", "light.d", "light.e"]}], "too_many_entities"),
        ([{"name": "A", "entities": []}], "page_empty"),
        ([{"name": " ", "entities": ["light.a"]}], "page_name_missing"),
        ([{"name": "x" * 19, "entities": ["light.a"]}], "page_name_too_long"),
        ([{"name": "é" * 10, "entities": ["light.a"]}], "page_name_too_long"),  # 20 bytes
    ],
)
async def test_options_refuse_pages_the_watch_cant_show(hass, pages, error):
    entry = make_entry(hass)
    result = await _configure(hass, entry, "buttons", {"pages": pages})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"pages": error}


async def test_saving_returns_to_the_menu_for_the_next_change(hass):
    entry = make_entry(hass, {"persistent": False, "pages": [PAGE]})
    with no_setup():
        result = await _open(hass, entry, "weather")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"weather_entity": "weather.home"})
        assert result["type"] is FlowResultType.MENU
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "connection"})
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"persistent": True})
        assert result["type"] is FlowResultType.MENU
        hass.config_entries.options.async_abort(result["flow_id"])
    assert entry.options == {"persistent": True, "pages": [PAGE], "weather_entity": "weather.home"}


async def test_firmware_dialog_uses_the_device_page_version_and_the_watch_kind(hass):
    from homeassistant.helpers import device_registry as dr

    from custom_components.pinetime.const import DOMAIN

    entry = make_entry(hass, {"persistent": False, "pages": []})
    hass.config_entries.async_update_entry(entry, data={**entry.data, "ha_control": False})
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.data["address"])}, sw_version="1.16.0"
    )
    with no_setup():
        result = await _open(hass, entry, "firmware")
        hass.config_entries.options.async_abort(result["flow_id"])
    assert result["description_placeholders"]["current"] == "Stock InfiniTime 1.16.0"
    defaults = {str(k): k.default() for k in result["data_schema"].schema if callable(getattr(k, "default", None))}
    assert defaults["firmware"] == "infinitime"


# --- what the dialogs do when things go wrong


async def test_a_watch_no_longer_listed_shows_the_list_again(hass, client):
    info = service_info()
    with heard(info):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        flow = hass.config_entries.flow._progress[result["flow_id"]]
        result = await flow.async_step_user({"device": "c7:2a:00:00:00:09"})
    assert result["step_id"] == "user"
    assert result["errors"] == {}


async def test_other_devices_are_not_listed(hass, client):
    other = service_info(address="C7:2A:00:00:00:03", manufacturer_data={}, name="Something")
    with heard(service_info(), other):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert options(result, "device") == [UNIQUE_ID, "other"]


async def test_an_ignored_watch_heard_gets_a_note(hass, client):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    MockConfigEntry(
        domain=DOMAIN, unique_id=UNIQUE_ID, data={"address": ADDRESS},
        source=config_entries.SOURCE_IGNORE,
    ).add_to_hass(hass)
    with heard(service_info()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert "ignored" in result["description_placeholders"]["ignored_note"]
    assert fields(result) == ["address"]


@pytest.mark.parametrize(
    ("patches", "error"),
    [
        ({"info": None}, "not_found_bluetooth"),
        ({"check": RuntimeError("bug")}, "unknown"),
    ],
)
async def test_check_errors(hass, client, patches, error):
    info = service_info()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=info
    )
    check = patch(f"{CF}.InfiniTimeWatch.async_check", side_effect=patches.get("check"))
    with last(patches.get("info", info)), check if "check" in patches else no_setup():
        result = await submit(hass, result, {"persistent": False})
    assert result["errors"] == {"base": error}


def test_reading_an_upload(hass, tmp_path, monkeypatch):
    from contextlib import contextmanager

    from custom_components.pinetime import config_flow
    from custom_components.pinetime.aioinfinitime import InvalidPackage

    from .conftest import dfu_zip

    upload = tmp_path / "upload.zip"
    upload.write_bytes(dfu_zip(b"12345"))

    @contextmanager
    def uploaded(_hass, _file_id):
        yield upload

    monkeypatch.setattr(config_flow, "process_uploaded_file", uploaded)
    assert config_flow._read_package(hass, "id").image == b"12345"
    monkeypatch.setattr(config_flow, "MAX_DOWNLOAD", 4)
    with pytest.raises(InvalidPackage, match="too big"):
        config_flow._read_package(hass, "id")


async def test_firmware_dialog_when_release_look_up_fails(hass, releases):
    from custom_components.pinetime.releases import ReleaseError

    releases.side_effect = ReleaseError("rate limited")
    entry = make_entry(hass)
    with no_setup():
        result = await _open(hass, entry, "firmware")
        hass.config_entries.options.async_abort(result["flow_id"])
    schema = result["data_schema"].schema
    key = next(k for k in schema if str(k) == "firmware")
    labels = {o["value"]: o["label"] for o in schema[key].config["options"]}
    assert labels == {"infinitime_ha": "InfiniTime HA", "infinitime": "Stock InfiniTime"}


async def test_file_install_needs_the_watch_loaded(hass):
    entry = make_entry(hass)
    with no_setup():
        result = await _open(hass, entry, "firmware")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"firmware": "infinitime_ha", "file": "6b1f1f0e-2d4a-4c1e-9b8e-0f5c2a7d3e41"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
