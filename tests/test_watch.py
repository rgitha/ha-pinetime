"""The watch end to end: link on request, layout and States, commands and
their results, pushes, reads, and the entities."""
import pytest
from homeassistant.components.bluetooth import BluetoothChange
from homeassistant.helpers import entity_registry as er

from custom_components.pinetime.aioinfinitime import protocol
from custom_components.pinetime.aioinfinitime.watch import NotConnected
from custom_components.pinetime.const import DOMAIN, EVENT_COMMAND, EVENT_WATCH_ACTION

from .conftest import ADDRESS, PAGES, FakeWatch, make_entry, service_info, settle, setup

WANTED = service_info(manufacturer_data={protocol.MANUFACTURER_ID: bytes([0x48, 0x11])})
QUIET = service_info()


async def advertise(hass, adverts, info=QUIET):
    adverts[-1](info, BluetoothChange.ADVERTISEMENT)
    await settle(hass)


def state_of(client: FakeWatch, page: int, tile: int) -> int:
    return client.states[(page, tile)][3]


async def test_link_wanted_sends_layout_and_states_then_closes(hass, booleans, bluetooth, adverts, client):
    await setup(hass, adverts)
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": "input_boolean.lamp"}, blocking=True)
    await advertise(hass, adverts, WANTED)
    assert client.pages == ["Home", "Night"]
    assert state_of(client, 0, 0) == protocol.State.ON
    assert state_of(client, 0, 1) == protocol.State.OFF
    assert state_of(client, 1, 0) == protocol.State.OFF
    assert not client.is_connected  # connect on demand: closed at once


async def test_layout_not_resent_while_ids_match(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    await advertise(hass, adverts, WANTED)
    layout_writes = [w for w in client.writes if w[0] == protocol.HostCode.LAYOUT_START]
    assert len(layout_writes) == 1
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert len([w for w in client.writes if w[0] == protocol.HostCode.LAYOUT_START]) == 1


async def test_queued_tap_toggles_and_answers(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    await advertise(hass, adverts, WANTED)  # the watch now holds the layout
    events = []
    hass.bus.async_listen(EVENT_COMMAND, lambda e: events.append(e.data))
    client.queued = [client.command(5, 0, 1, protocol.Action.TOGGLE)]
    await advertise(hass, adverts, WANTED)
    assert hass.states.get("input_boolean.fan").state == "on"
    assert client.results == [(5, protocol.Result.DONE)]
    assert state_of(client, 0, 1) == protocol.State.ON  # the new state follows
    assert events[0]["entity_id"] == "input_boolean.fan"
    assert events[0]["action"] == "toggle"
    assert events[0]["result"] == "done"
    assert events[0]["device_id"] is not None
    assert entry.runtime_data.last_command == events[0]
    assert not client.is_connected


async def test_activity_names_the_watch(hass, booleans, bluetooth, adverts, client):
    """A watch event in the service call's own context comes first, so HA's
    activity shows the watch (by its device name) as what made the change."""
    await setup(hass, adverts)
    await advertise(hass, adverts, WANTED)
    actions = []
    hass.bus.async_listen(EVENT_WATCH_ACTION, lambda e: actions.append(e))
    client.queued = [client.command(6, 0, 1, protocol.Action.TOGGLE)]
    await advertise(hass, adverts, WANTED)
    state = hass.states.get("input_boolean.fan")
    assert state.state == "on"
    assert len(actions) == 1
    assert actions[0].context.id == state.context.id
    assert state.context.origin_event.event_type == EVENT_WATCH_ACTION  # what the activity shows
    assert actions[0].data["action"] == "Toggle"
    assert actions[0].data["entity_name"] == state.name
    assert actions[0].data["name"]

    from custom_components.pinetime.logbook import async_describe_events
    described = {}
    async_describe_events(hass, lambda domain, event_type, describe: described.setdefault(event_type, describe))
    entry = described[EVENT_WATCH_ACTION](actions[0])
    assert entry == {"name": actions[0].data["name"], "message": f"Toggle on {state.name}"}


async def test_tap_under_an_older_layout_fails(hass, booleans, bluetooth, adverts, client):
    await setup(hass, adverts)
    client.layout_id = 1234  # the watch holds other pages
    client.queued = [client.command(6, 0, 0, protocol.Action.TOGGLE)]
    await advertise(hass, adverts, WANTED)
    assert client.results == [(6, protocol.Result.FAILED)]
    assert hass.states.get("input_boolean.lamp").state == "off"
    assert client.pages == ["Home", "Night"]  # and the new layout went out


async def test_tap_on_unavailable_entity(hass, booleans, bluetooth, adverts, client):
    await setup(hass, adverts)
    await advertise(hass, adverts, WANTED)
    hass.states.async_set("input_boolean.heater", "unavailable")
    await settle(hass)
    client.queued = [client.command(7, 1, 0, protocol.Action.TOGGLE)]
    await advertise(hass, adverts, WANTED)
    assert client.results[-1] == (7, protocol.Result.UNAVAILABLE)


async def test_outside_change_is_pushed(hass, booleans, bluetooth, adverts, client):
    await setup(hass, adverts)
    await advertise(hass, adverts, WANTED)
    connects = client.connects
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": "input_boolean.heater"}, blocking=True)
    await settle(hass)
    assert client.connects == connects + 1
    assert state_of(client, 1, 0) == protocol.State.ON
    assert not client.is_connected


async def test_stay_connected_holds_the_link_and_taps_go_through(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts, persistent=True)
    entry.runtime_data._async_check()
    await advertise(hass, adverts)
    assert client.is_connected
    assert client.pages == ["Home", "Night"]
    client.tap(8, 0, 0, protocol.Action.TURN_ON)
    await settle(hass)
    assert hass.states.get("input_boolean.lamp").state == "on"
    assert client.results == [(8, protocol.Result.DONE)]
    assert state_of(client, 0, 0) == protocol.State.ON
    assert client.is_connected
    await hass.config_entries.async_unload(entry.entry_id)
    assert not client.is_connected


async def test_sensors_from_a_read(hass, booleans, bluetooth, adverts, client):
    client.heart_rate = 64
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("sensor.pinetime_battery").state == "80"
    assert hass.states.get("sensor.pinetime_heart_rate").state == "64"
    assert hass.states.get("sensor.pinetime_steps_today").state == "1234"
    assert hass.states.get("binary_sensor.pinetime_connection_status").state == "on"


async def test_heart_rate_not_measured_is_unknown(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("sensor.pinetime_heart_rate").state == "unknown"


async def test_failed_read_shows_unreachable(hass, booleans, bluetooth, adverts, client):
    entry = await setup(hass, adverts)
    client.fail_connect = True
    with pytest.raises(NotConnected):
        await entry.runtime_data.async_user_read()
    await settle(hass)
    assert hass.states.get("binary_sensor.pinetime_connection_status").state == "off"


async def test_no_pages_clears_the_watch(hass, booleans, bluetooth, adverts, client):
    client.pages = ["Old"]
    client.layout_id = 1234
    await setup(hass, adverts, pages=[])
    await advertise(hass, adverts, WANTED)
    assert client.connects >= 1
    assert client.pages == []
    assert client.layout_id == protocol.Layout(()).layout_id


async def test_status_change_flag_reads_the_watch(hass, booleans, bluetooth, adverts, client):
    """The watch flags a status change in its advertisement: HA connects and
    reads the sensors and Status."""
    client.has_status = True
    entry = await setup(hass, adverts)
    client.battery = 55
    await advertise(hass, adverts, service_info(manufacturer_data={protocol.MANUFACTURER_ID: bytes([0x48, 0x12])}))
    await settle(hass)
    assert hass.states.get("sensor.pinetime_battery").state == "55"
    assert entry.runtime_data.watch.status is not None


def status_advert(sequence: int):
    flags = 0x10 | protocol.ADVERT_STATUS_CHANGED | (sequence << protocol.ADVERT_STATUS_SEQUENCE_SHIFT)
    return service_info(manufacturer_data={protocol.MANUFACTURER_ID: bytes([0x48, flags])})


async def test_each_status_change_number_is_read_once(hass, booleans, bluetooth, adverts, client):
    """A new change number is read; the same one again (Home Assistant
    seeing it a second time) is not, and the next one is."""
    client.has_status = True
    entry = await setup(hass, adverts)
    await advertise(hass, adverts, status_advert(1))
    connects = client.connects
    await advertise(hass, adverts, status_advert(1))
    entry.runtime_data._async_check()
    await settle(hass)
    assert client.connects == connects
    client.battery = 40
    await advertise(hass, adverts, status_advert(2))
    assert client.connects == connects + 1
    assert hass.states.get("sensor.pinetime_battery").state == "40"


async def test_status_change_skipped_or_failed_is_read_at_a_check(hass, booleans, bluetooth, adverts, client):
    """Home Assistant passes on an advertisement only when it changes: a
    status change whose read failed is read again at a later check."""
    client.has_status = True
    entry = await setup(hass, adverts)
    coordinator = entry.runtime_data
    client.fail_connect = True
    await advertise(hass, adverts, status_advert(3))
    client.fail_connect = False
    client.battery = 35
    connects = client.connects
    coordinator._async_check()  # too soon after the failure
    await settle(hass)
    assert client.connects == connects
    coordinator._status_failed_at -= 100
    coordinator._async_check()
    await settle(hass)
    assert client.connects == connects + 1
    assert hass.states.get("sensor.pinetime_battery").state == "35"
    coordinator._async_check()  # answered: not read again
    await settle(hass)
    assert client.connects == connects + 1


async def test_old_start_page_setting_is_removed(hass, booleans, bluetooth, adverts, client):
    entry = make_entry(hass, {"persistent": False, "pages": PAGES, "start_page": 1})
    er.async_get(hass).async_get_or_create(
        "select", DOMAIN, f"{ADDRESS}_start_page", config_entry=entry
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert "start_page" not in entry.options
    assert er.async_get(hass).async_get_entity_id("select", DOMAIN, f"{ADDRESS}_start_page") is None
