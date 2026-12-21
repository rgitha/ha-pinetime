"""How entities show as tiles, and which service a command calls."""
from homeassistant.core import State as HaState
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pinetime.aioinfinitime import protocol as p
from custom_components.pinetime.coordinator import (
    command_service,
    tile_layout,
    tile_state,
    watch_action_text,
)


async def test_light_tile(hass):
    hass.states.async_set("light.desk", "on", {
        "friendly_name": "Desk lamp", "supported_color_modes": ["color_temp", "hs"],
        "min_color_temp_kelvin": 2000, "max_color_temp_kelvin": 6500,
        "color_mode": "color_temp", "brightness": 128, "color_temp_kelvin": 3000,
    })
    layout = tile_layout(hass, "light.desk")
    assert layout.domain is p.Domain.LIGHT
    assert layout.features == p.Features.BRIGHTNESS | p.Features.COLOR_TEMP | p.Features.COLOR
    assert layout.name == "Desk lamp"
    assert layout.range == p.TileRange(2000, 6500, 0)
    state = tile_state("light.desk", hass.states.get("light.desk"))
    assert state == p.TileState(p.State.ON, 50, 3000, p.VALUE_NONE)


async def test_onoff_light_has_no_popup(hass):
    hass.states.async_set("light.porch", "off", {"supported_color_modes": ["onoff"]})
    assert tile_layout(hass, "light.porch").features == p.Features.NONE
    assert tile_state("light.porch", hass.states.get("light.porch")) == p.TileState(p.State.OFF)


async def test_fan_tile(hass):
    hass.states.async_set("fan.ceiling", "on", {"supported_features": 1, "percentage_step": 16.67, "percentage": 50})
    layout = tile_layout(hass, "fan.ceiling")
    assert layout.features == p.Features.FAN_SPEED
    assert layout.range == p.TileRange(0, 6, 17)  # 6 speeds, in steps of 17 %
    assert tile_state("fan.ceiling", hass.states.get("fan.ceiling")).level == 50
    hass.states.async_set("fan.three", "on", {"supported_features": 1, "percentage_step": 33.333333})
    assert tile_layout(hass, "fan.three").range == p.TileRange(0, 3, 33)
    hass.states.async_set("fan.fine", "on", {"supported_features": 1})
    assert tile_layout(hass, "fan.fine").range == p.TileRange(0, 100, 1)  # no step: percent


async def test_cover_tile(hass):
    hass.states.async_set("cover.blind", "opening", {"supported_features": 15, "current_position": 30})
    assert tile_layout(hass, "cover.blind").features == p.Features.COVER_POSITION
    assert tile_state("cover.blind", hass.states.get("cover.blind")) == p.TileState(p.State.OPENING, 30)


async def test_climate_tile_celsius_and_fahrenheit(hass):
    attrs = {"supported_features": 1, "min_temp": 7, "max_temp": 35, "current_temperature": 21.4, "temperature": 22}
    hass.states.async_set("climate.hall", "heat", attrs)
    assert tile_layout(hass, "climate.hall").range == p.TileRange(70, 350, 5, p.Unit.CELSIUS)
    assert tile_state("climate.hall", hass.states.get("climate.hall")) == p.TileState(p.State.HEAT, p.LEVEL_NONE, 214, 220)
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert tile_layout(hass, "climate.hall").range.unit == p.Unit.FAHRENHEIT
    assert tile_layout(hass, "climate.hall").range.step == 10


async def test_missing_entity_shows_unavailable(hass):
    layout = tile_layout(hass, "switch.gone")
    assert layout.name == "gone"
    assert tile_state("switch.gone", None) == p.TileState()
    assert tile_state("switch.gone", HaState("switch.gone", "unknown")) == p.TileState()


def test_scene_is_always_available():
    assert tile_state("scene.movie", HaState("scene.movie", "2026-12-18T10:00:00")).state is p.State.OFF


def _state(entity_id, value="on", **attrs):
    return HaState(entity_id, value, attrs)


def test_command_services():
    assert command_service("light.a", _state("light.a"), p.Action.TOGGLE, 0) == ("light", "toggle", {"entity_id": "light.a"})
    assert command_service("scene.a", _state("scene.a"), p.Action.RUN, 0) == ("scene", "turn_on", {"entity_id": "scene.a"})
    assert command_service("cover.a", _state("cover.a"), p.Action.STOP, 0)[1] == "stop_cover"
    assert command_service("cover.a", _state("cover.a"), p.Action.SET_LEVEL, 40)[2]["position"] == 40
    assert command_service("light.a", _state("light.a"), p.Action.SET_LEVEL, 40)[2]["brightness_pct"] == 40
    assert command_service("fan.a", _state("fan.a"), p.Action.SET_LEVEL, 40)[1] == "set_percentage"
    assert command_service("light.a", _state("light.a"), p.Action.SET_COLOR_TEMP, 2700)[2]["color_temp_kelvin"] == 2700
    hue = command_service("light.a", _state("light.a", hs_color=[10, 60]), p.Action.SET_HUE, 200)
    assert hue[2]["hs_color"] == [200, 60.0]
    assert command_service("climate.a", _state("climate.a", "heat"), p.Action.SET_TARGET_TEMP, 215)[2]["temperature"] == 21.5


def test_commands_that_dont_apply():
    assert command_service("scene.a", _state("scene.a"), p.Action.TOGGLE, 0) is None
    assert command_service("switch.a", _state("switch.a"), p.Action.SET_LEVEL, 50) is None
    assert command_service("light.a", _state("light.a"), p.Action.SET_LEVEL, 150) is None
    assert command_service("light.a", _state("light.a"), 99, 0) is None


async def test_area_shown_only_when_the_page_shows_areas(hass):
    """The entity's own area, else its device's; none when the page doesn't
    show areas or neither has one."""
    bedroom = ar.async_get(hass).async_create("Bedroom")
    kitchen = ar.async_get(hass).async_create("Kitchen")
    config = MockConfigEntry(domain="demo")
    config.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config.entry_id, identifiers={("demo", "lamp")}
    )
    dr.async_get(hass).async_update_device(device.id, area_id=kitchen.id)
    entities = er.async_get(hass)
    own = entities.async_get_or_create(
        "light", "demo", "own", device_id=device.id, original_name="Main Light", has_entity_name=True
    )
    entities.async_update_entity(own.entity_id, area_id=bedroom.id)
    from_device = entities.async_get_or_create("light", "demo", "device", device_id=device.id)
    for entity_id in (own.entity_id, from_device.entity_id, "light.loose"):
        hass.states.async_set(entity_id, "on", {"friendly_name": "Main Light"})
    assert tile_layout(hass, own.entity_id, True).area == "Bedroom"
    assert tile_layout(hass, from_device.entity_id, True).area == "Kitchen"
    assert tile_layout(hass, "light.loose", True).area == ""
    assert tile_layout(hass, own.entity_id).area == ""


def test_watch_action_text():
    assert watch_action_text("fan.a", p.Action.SET_LEVEL) == "Set fan speed"
    assert watch_action_text("light.a", p.Action.SET_LEVEL) == "Set brightness"
    assert watch_action_text("light.a", p.Action.SET_HUE) == "Set colour"
    assert watch_action_text("switch.a", p.Action.TOGGLE) == "Toggle"
    assert watch_action_text("switch.a", 250) == "Use"
