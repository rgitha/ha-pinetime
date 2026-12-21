"""When to link to the watch, and what goes over the link.

The watch is read about once a minute while it is heard: every
``CHECK_INTERVAL`` seconds, a read is started when the last successful read
and the last background attempt are older than ``STALE_AFTER``. A watch heard
again after it was gone is read straight away. After failed background reads
in a row, the next waits ``FAILED_READ_BACKOFF`` (2, 3, then 5 minutes); any
successful exchange resets it. Background reads run one at a time across all
watches (``_BACKGROUND_READS``).

The watch asks for a link with the link-wanted flag in its advertisement
(HA Control just opened, or a tap waiting): Home Assistant links at once, as
a request with the user's deadline.

When one of the tiles' entities changes outside the watch, its State is
pushed: over the open link with Stay connected, or over a short link opened
for it with connect on demand. A push that fails is made up by the next read.

A Command from the watch calls the matching service, fires
``pinetime_command``, then writes Command result. A command sent under
another layout than the one Home Assistant holds now (the pages changed
since) is refused, as its page and tile may point at another entity.

A firmware install holds the link for the whole transfer: reads, pushes and
the layout wait until it ends. The firmware version each read brings goes on
the device page.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from bleak.exc import BleakError
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components import bluetooth, persistent_notification
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.core import (
    State as HaState,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.unit_conversion import TemperatureConverter

from .aioinfinitime import dfu, protocol
from .aioinfinitime.protocol import (
    Action,
    Command,
    Domain,
    Features,
    Layout,
    PageLayout,
    Result,
    State,
    TileLayout,
    TileRange,
    TileState,
)
from .aioinfinitime.watch import (
    InfiniTimeWatch,
    LowBattery,
    NotConnected,
    WatchBusy,
    WatchError,
)
from .const import (
    CHECK_INTERVAL,
    CONF_FIRMWARE,
    CONF_HA_CONTROL,
    CONF_PAGE_AREAS,
    CONF_PAGE_ENTITIES,
    CONF_PAGE_NAME,
    CONF_PAGES,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    EVENT_COMMAND,
    EVENT_WATCH_ACTION,
    FAILED_READ_BACKOFF,
    FIRMWARE_HA,
    FIRMWARE_STOCK,
    SERVICE_TIMEOUT,
    STALE_AFTER,
    STATUS_RETRY,
    STATUS_RETRY_MAX,
    WEATHER_RESEND,
)
from .releases import Release

if TYPE_CHECKING:
    from . import InfiniTimeConfigEntry

_LOGGER = logging.getLogger(__name__)

# One background read at a time, across all watches.
_BACKGROUND_READS: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_background_reads")

_COLOR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
_HVAC_STATES = {
    "off": State.OFF,
    "heat": State.HEAT,
    "cool": State.COOL,
    "heat_cool": State.HEAT_COOL,
    "auto": State.AUTO,
    "dry": State.DRY,
    "fan_only": State.FAN_ONLY,
}
_COVER_STATES = {
    "open": State.OPEN,
    "closed": State.CLOSED,
    "opening": State.OPENING,
    "closing": State.CLOSING,
}
# Feature bits of the entities' own supported_features.
_FAN_SET_SPEED = 1
_COVER_SET_POSITION = 4
_CLIMATE_TARGET_TEMPERATURE = 1


# ----------------------------------------------------------------- tiles
def _tenths(value: Any) -> int:
    try:
        return round(float(value) * 10)
    except (TypeError, ValueError):
        return protocol.VALUE_NONE


def area_name(hass: HomeAssistant, entity_id: str) -> str:
    """The entity's area, else its device's area; empty when neither has one."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return ""
    area_id = entry.area_id
    if area_id is None and entry.device_id is not None:
        device = dr.async_get(hass).async_get(entry.device_id)
        area_id = device.area_id if device is not None else None
    if area_id is None:
        return ""
    area = ar.async_get(hass).async_get_area(area_id)
    return area.name if area is not None else ""


def tile_layout(hass: HomeAssistant, entity_id: str, show_area: bool = False) -> TileLayout:
    """How one entity shows as a tile: its domain, the popup's controls its
    features allow, its name, a range where the popup needs one, and its
    area when its page shows areas."""
    domain = protocol.DOMAINS[entity_id.split(".", 1)[0]]
    state = hass.states.get(entity_id)
    name = state.name if state is not None else entity_id.split(".", 1)[1]
    attrs = state.attributes if state is not None else {}
    supported = int(attrs.get("supported_features") or 0)
    features = Features.NONE
    tile_range: TileRange | None = None
    if domain is Domain.LIGHT:
        modes = set(attrs.get("supported_color_modes") or [])
        if modes - {"onoff", "unknown"}:
            features |= Features.BRIGHTNESS
        if "color_temp" in modes:
            features |= Features.COLOR_TEMP
            minimum = attrs.get("min_color_temp_kelvin")
            maximum = attrs.get("max_color_temp_kelvin")
            if minimum and maximum:
                tile_range = TileRange(int(minimum), int(maximum), 0)
        if modes & _COLOR_MODES:
            features |= Features.COLOR
    elif domain is Domain.FAN:
        if supported & _FAN_SET_SPEED:
            features |= Features.FAN_SPEED
            # The range's maximum is the number of speeds (100 / percentage
            # step, as HA's own fan control counts them); its step the step in
            # percent, for fans with more speeds than the watch names.
            step = float(attrs.get("percentage_step") or 1) or 1.0
            tile_range = TileRange(0, max(1, round(100 / step)), max(1, round(step)))
    elif domain is Domain.COVER:
        if supported & _COVER_SET_POSITION:
            features |= Features.COVER_POSITION
    elif domain is Domain.CLIMATE:
        if supported & _CLIMATE_TARGET_TEMPERATURE:
            features |= Features.TARGET_TEMP
            fahrenheit = hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT
            step = attrs.get("target_temp_step") or (1.0 if fahrenheit else 0.5)
            tile_range = TileRange(
                _tenths(attrs.get("min_temp")),
                _tenths(attrs.get("max_temp")),
                _tenths(step),
                protocol.Unit.FAHRENHEIT if fahrenheit else protocol.Unit.CELSIUS,
            )
    area = area_name(hass, entity_id) if show_area else ""
    return TileLayout(domain, features, name, tile_range, area)


def tile_state(entity_id: str, state: HaState | None) -> TileState:
    """The State message's values for one entity."""
    if state is None or state.state == STATE_UNAVAILABLE:
        return TileState()
    domain = protocol.DOMAINS[entity_id.split(".", 1)[0]]
    attrs = state.attributes
    if domain is Domain.SCENE:
        return TileState(State.OFF)  # a scene has no on or off: it's available
    if state.state == STATE_UNKNOWN:
        return TileState()
    if domain is Domain.COVER:
        position = attrs.get("current_position")
        return TileState(
            _COVER_STATES.get(state.state, State.UNAVAILABLE),
            int(position) if position is not None else protocol.LEVEL_NONE,
        )
    if domain is Domain.CLIMATE:
        return TileState(
            _HVAC_STATES.get(state.state, State.UNAVAILABLE),
            protocol.LEVEL_NONE,
            _tenths(attrs.get("current_temperature")),
            _tenths(attrs.get("temperature")),
        )
    on = state.state == "on"
    level = protocol.LEVEL_NONE
    value_a = value_b = protocol.VALUE_NONE
    if domain is Domain.LIGHT and on:
        if (brightness := attrs.get("brightness")) is not None:
            level = round(int(brightness) * 100 / 255)
        mode = attrs.get("color_mode")
        if mode == "color_temp" and attrs.get("color_temp_kelvin") is not None:
            value_a = int(attrs["color_temp_kelvin"])
        elif mode in _COLOR_MODES and attrs.get("hs_color"):
            value_b = round(float(attrs["hs_color"][0]))
    elif domain is Domain.FAN and on:
        if (percentage := attrs.get("percentage")) is not None:
            level = int(percentage)
    return TileState(State.ON if on else State.OFF, level, value_a, value_b)


def command_service(
    entity_id: str, state: HaState, action: int, value: int
) -> tuple[str, str, dict[str, Any]] | None:
    """The service call for a command: (domain, service, data), or None if
    the action doesn't apply to the entity."""
    domain = entity_id.split(".", 1)[0]
    data: dict[str, Any] = {ATTR_ENTITY_ID: entity_id}
    if action == Action.TOGGLE and domain in {"light", "switch", "input_boolean", "fan", "cover", "climate"}:
        return domain, "toggle", data
    if action == Action.TURN_ON and domain in {"light", "switch", "input_boolean", "fan", "climate", "script"}:
        return domain, "turn_on", data
    if action == Action.TURN_OFF and domain in {"light", "switch", "input_boolean", "fan", "climate", "script"}:
        return domain, "turn_off", data
    if action == Action.RUN and domain in {"scene", "script"}:
        return domain, "turn_on", data
    if domain == "cover":
        if action == Action.OPEN:
            return domain, "open_cover", data
        if action == Action.CLOSE:
            return domain, "close_cover", data
        if action == Action.STOP:
            return domain, "stop_cover", data
        if action == Action.SET_LEVEL and 0 <= value <= 100:
            return domain, "set_cover_position", {**data, "position": value}
    if action == Action.SET_LEVEL and 0 <= value <= 100:
        if domain == "light":
            return domain, "turn_on", {**data, "brightness_pct": value}
        if domain == "fan":
            return domain, "set_percentage", {**data, "percentage": value}
    if domain == "light" and action == Action.SET_COLOR_TEMP and value > 0:
        return domain, "turn_on", {**data, "color_temp_kelvin": value}
    if domain == "light" and action == Action.SET_HUE and 0 <= value <= 360:
        saturation = 100.0
        if hs := state.attributes.get("hs_color"):
            saturation = float(hs[1]) or 100.0
        return domain, "turn_on", {**data, "hs_color": [value % 360, saturation]}
    if domain == "climate" and action == Action.SET_TARGET_TEMP and value != protocol.VALUE_NONE:
        return domain, "set_temperature", {**data, "temperature": value / 10}
    return None


_ACTION_TEXT = {
    Action.TOGGLE: "Toggle",
    Action.TURN_ON: "Turn on",
    Action.TURN_OFF: "Turn off",
    Action.RUN: "Run",
    Action.OPEN: "Open",
    Action.CLOSE: "Close",
    Action.STOP: "Stop",
    Action.SET_COLOR_TEMP: "Set colour temperature",
    Action.SET_HUE: "Set colour",
    Action.SET_TARGET_TEMP: "Set target temperature",
}
_LEVEL_TEXT = {"light": "Set brightness", "fan": "Set fan speed", "cover": "Set position"}


def watch_action_text(entity_id: str, action: int) -> str:
    """What a watch button did, in words, for Home Assistant's activity."""
    if action == Action.SET_LEVEL:
        return _LEVEL_TEXT.get(entity_id.split(".", 1)[0], "Set level")
    try:
        return _ACTION_TEXT.get(Action(action), "Use")
    except ValueError:
        return "Use"


def configured_pages(options: dict[str, Any]) -> list[tuple[str, list[str], bool]]:
    """The pages from Configure: (name, entity IDs, show areas), within the
    watch's limits."""
    pages: list[tuple[str, list[str], bool]] = []
    for page in options.get(CONF_PAGES, [])[: protocol.MAX_PAGES]:
        entities = [
            entity_id
            for entity_id in page.get(CONF_PAGE_ENTITIES, [])
            if entity_id.split(".", 1)[0] in protocol.DOMAINS
        ][: protocol.TILES_PER_PAGE]
        pages.append((str(page.get(CONF_PAGE_NAME, "")), entities, bool(page.get(CONF_PAGE_AREAS))))
    return pages


# ------------------------------------------------------------- coordinator
class InfiniTimeCoordinator(ActiveBluetoothDataUpdateCoordinator[None]):
    """One watch: being heard, reads, the link-wanted flag, pushes and
    commands."""

    def __init__(
        self, hass: HomeAssistant, entry: InfiniTimeConfigEntry, watch: InfiniTimeWatch
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            address=watch.address,
            mode=bluetooth.BluetoothScanningMode.PASSIVE,
            needs_poll_method=self._needs_poll,
            poll_method=self._poll,
            connectable=True,
        )
        self.config_entry = entry
        self.watch = watch
        self.pages = configured_pages(dict(entry.options))
        # The options this load was set up with: saving others reloads it.
        self.loaded_options = dict(entry.options)
        self._firmware_source_callbacks: list[CALLBACK_TYPE] = []
        self._release_callbacks: list[Callable[[str, Release | None], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._stopped = False
        self._failed_reads = 0
        self._read_when_heard = False
        self._link_task: asyncio.Task[None] | None = None  # answering the link-wanted flag
        # The status change number of the last flagged advertisement answered
        # by a read, so a flag missed or not answered is read at the next check.
        self._status_answered: int | None = None
        self._status_failures = 0  # status reads failed in a row
        self._status_failed_at: float | None = None  # monotonic
        self._push_task: asyncio.Task[None] | None = None
        self.last_command: dict[str, Any] | None = None  # for diagnostics
        self.firmware_progress: int | None = None  # percent sent while installing, else None
        # ("sending", try) or ("waiting", try that lost pieces) while installing, else None
        self.install_stage: tuple[str, int] | None = None
        self._firmware_task: asyncio.Task[str | None] | None = None  # an install from a file
        self._sw_version: str | None = None  # the firmware version on the device page
        # HA Control or stock InfiniTime, as the last link found it; the
        # entities were set up for this.
        self.ha_control_mode: bool = bool(entry.data.get(CONF_HA_CONTROL, True))
        self.weather_entity: str | None = entry.options.get(CONF_WEATHER_ENTITY) or None
        self._weather_sent: tuple[Any, ...] | None = None  # what was last sent
        self._weather_sent_at: float | None = None  # monotonic
        self._weather_task: asyncio.Task[None] | None = None
        self._weather_sent_status: protocol.Status | None = None

    # ------------------------------------------------------------ content
    @property
    def ha_control(self) -> bool:
        """The watch runs InfiniTime HA, as the last link found (or as set up)."""
        if self.watch.ha_control is not None:
            return self.watch.ha_control
        return self.ha_control_mode

    def layout(self) -> Layout | None:
        """The layout the watch should hold, from the pages and the entities
        as they are now (no pages clears the watch's); None on stock
        InfiniTime."""
        if not self.ha_control_mode:
            return None
        return Layout(
            tuple(
                PageLayout(name, tuple(tile_layout(self.hass, e, show_areas) for e in entities))
                for name, entities, show_areas in self.pages
            )
        )

    def states(self) -> dict[tuple[int, int], TileState]:
        return {
            (page, tile): tile_state(entity_id, self.hass.states.get(entity_id))
            for page, (_name, entities, _areas) in enumerate(self.pages)
            for tile, entity_id in enumerate(entities)
        }

    @property
    def route_available(self) -> bool:
        return self._available

    @property
    def reachable(self) -> bool:
        """Connection status: heard (or linked), and the last exchange didn't fail."""
        return (self._available or self.watch.connected) and self.watch.exchange_ok is not False

    # -------------------------------------------------------------- start
    @callback
    def async_start(self) -> CALLBACK_TYPE:
        entity_ids = [e for _name, entities, _areas in self.pages for e in entities]
        self._unsubs = [
            super().async_start(),
            self.watch.add_command_callback(self._on_command),
            self.watch.add_link_callback(self._on_link),
            self.watch.add_exchange_callback(self._on_exchange),
            self.watch.add_mode_callback(self._on_mode),
            self.watch.add_status_callback(self._on_status),
            async_track_time_interval(self.hass, self._async_check, timedelta(seconds=CHECK_INTERVAL)),
        ]
        if entity_ids:
            self._unsubs.append(
                async_track_state_change_event(self.hass, entity_ids, self._on_entity_change)
            )
        if self.weather_entity:
            self._unsubs.append(
                async_track_state_change_event(self.hass, [self.weather_entity], self._on_weather_change)
            )
        return self.async_stop_reads

    @callback
    def async_stop_reads(self) -> None:
        """Stop linking to the watch (before unloading). Safe to call twice."""
        self._stopped = True
        unsubs, self._unsubs = self._unsubs, []
        for unsub in unsubs:
            unsub()
        self._debounced_poll.async_cancel()
        for task in (self._link_task, self._push_task, self._firmware_task, self._weather_task):
            if task is not None:
                task.cancel()

    @property
    def failed_reads(self) -> int:
        """Background reads failed in a row."""
        return self._failed_reads

    @property
    def installing(self) -> bool:
        return self.firmware_progress is not None

    @callback
    def async_update_listeners(self) -> None:
        self._sync_sw_version()
        super().async_update_listeners()

    def _sync_sw_version(self) -> None:
        """The firmware version, as last read, on the device page."""
        version = self.watch.firmware_version
        if version is None or version == self._sw_version:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device_by_identifier((DOMAIN, self.address), self.config_entry.entry_id)
        if device is None:
            return
        registry.async_update_device(device.id, sw_version=version)
        self._sw_version = version

    @callback
    def async_add_firmware_source_listener(self, cb: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call cb when the firmware update source changes (no reload)."""
        self._firmware_source_callbacks.append(cb)
        return lambda: self._firmware_source_callbacks.remove(cb)

    @callback
    def async_firmware_source_changed(self) -> None:
        for cb in list(self._firmware_source_callbacks):
            cb()

    @callback
    def async_add_release_listener(
        self, cb: Callable[[str, Release | None], None]
    ) -> CALLBACK_TYPE:
        """Call cb with a source's latest release when it is looked up
        elsewhere (the Watch firmware dialog)."""
        self._release_callbacks.append(cb)
        return lambda: self._release_callbacks.remove(cb)

    @callback
    def async_release_found(self, source: str, release: Release | None) -> None:
        for cb in list(self._release_callbacks):
            cb(source, release)

    # ------------------------------------------------------ watch reports
    @callback
    def _on_exchange(self, ok: bool) -> None:
        if ok:
            self._failed_reads = 0
        self.async_update_listeners()

    @callback
    def _on_mode(self, ha_control: bool) -> None:
        """A link found HA Control, or found it gone: set the entities up for
        it (same entry, reloaded)."""
        if ha_control == self.ha_control_mode or self._stopped:
            return
        _LOGGER.info(
            "%s runs %s now; reloading its entities",
            self.address, "InfiniTime HA" if ha_control else "InfiniTime without HA Control",
        )
        entry = self.config_entry
        # Get updates from follows the firmware the watch now runs.
        source = FIRMWARE_HA if ha_control else FIRMWARE_STOCK
        self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_HA_CONTROL: ha_control},
            options={**entry.options, CONF_FIRMWARE: source},
        )
        self.ha_control_mode = ha_control
        entry.async_create_background_task(self.hass, self._async_reload_when_idle(), f"{DOMAIN} mode reload")

    async def _async_reload_when_idle(self) -> None:
        """Reload once the exchange that found the change has ended, so it
        isn't cut short."""
        for _ in range(60):
            if not self.watch.busy:
                break
            await asyncio.sleep(0.5)
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    @callback
    def _on_status(self, status: protocol.Status) -> None:
        self.async_update_listeners()
        if status.no_weather:
            self._on_weather_change(None)  # the watch says it has none: send it

    @callback
    def _on_link(self, up: bool) -> None:
        self.async_update_listeners()
        if not up:
            self._async_check()  # Stay connected: reconnect after a drop

    @callback
    def _on_command(self, command: Command, layout_id: int) -> None:
        """A Command from the watch: queued now (eagerly), so the link stays
        open for it."""
        if self._stopped:
            return
        self.config_entry.async_create_background_task(
            self.hass, self._async_command(command, layout_id), f"{DOMAIN} command", eager_start=True
        )

    async def _async_command(self, command: Command, layout_id: int) -> None:
        async def run() -> None:
            result = await self._async_execute(command, layout_id)
            await self.watch.write(protocol.encode_command_result(command.sequence, result))

        try:
            await self.watch.async_run("command", run, user=True)
        except WatchError as err:
            _LOGGER.warning("%s: couldn't answer a command from the watch: %s", self.address, err)

    def _command_entity(self, command: Command) -> str | None:
        if command.page >= len(self.pages):
            return None
        entities = self.pages[command.page][1]
        return entities[command.tile] if command.tile < len(entities) else None

    async def _async_execute(self, command: Command, layout_id: int) -> Result:
        layout = self.layout()
        if layout is None or layout_id != layout.layout_id:
            _LOGGER.info(
                "%s: refused a command sent under an older layout (pages changed since)",
                self.address,
            )
            return Result.FAILED
        entity_id = self._command_entity(command)
        if entity_id is None:
            return Result.FAILED
        state = self.hass.states.get(entity_id)
        if state is None or state.state == STATE_UNAVAILABLE:
            return Result.UNAVAILABLE
        call = command_service(entity_id, state, command.action, command.value)
        if call is None:
            _LOGGER.info("%s: action %s doesn't apply to %s", self.address, command.action, entity_id)
            return Result.FAILED
        domain, service, data = call
        result = Result.DONE
        context = Context()
        self.hass.bus.async_fire(
            EVENT_WATCH_ACTION,
            {
                "name": self._watch_name(),
                ATTR_ENTITY_ID: entity_id,
                "entity_name": state.name,
                "action": watch_action_text(entity_id, command.action),
            },
            context=context,
        )
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT):
                await self.hass.services.async_call(
                    domain, service, data, blocking=True, context=context
                )
        except (HomeAssistantError, TimeoutError, ValueError) as err:
            _LOGGER.warning("%s: %s.%s for %s failed: %s", self.address, domain, service, entity_id, err)
            result = Result.FAILED
        try:
            action = Action(command.action).name.lower()
        except ValueError:
            action = str(command.action)
        event = {
            "device_id": self._device_id(),
            ATTR_ENTITY_ID: entity_id,
            "action": action,
            "value": command.value,
            "result": result.name.lower(),
        }
        self.last_command = event
        self.hass.bus.async_fire(EVENT_COMMAND, event, context=context)
        return result

    def _watch_name(self) -> str:
        """The watch's name as the device page shows it."""
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, self.address), self.config_entry.entry_id
        )
        if device is not None and (device.name_by_user or device.name):
            return str(device.name_by_user or device.name)
        return self.config_entry.title

    def _device_id(self) -> str | None:
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, self.address), self.config_entry.entry_id
        )
        return device.id if device is not None else None

    # ----------------------------------------------------------- pushes
    @callback
    def _on_entity_change(self, _event: Event[EventStateChangedData]) -> None:
        """A tile's entity changed: push its State if it differs from what
        the watch was last sent."""
        if self._stopped or self.hass.state is not CoreState.running or self.installing:
            return  # while installing: the first read afterwards sends it
        if self._push_task is not None and not self._push_task.done():
            return  # the push waiting for its turn sends every change
        if not self.watch.connected and not self._available:
            return  # not heard: the next read sends it
        if not self.watch.states_pending() and not self.watch.layout_pending():
            return
        self._push_task = self.config_entry.async_create_background_task(
            self.hass, self._async_push(), f"{DOMAIN} push"
        )

    async def _async_push(self) -> None:
        async def push() -> None:
            await self.watch.send_states()

        if not self.watch.states_pending() and not self.watch.layout_pending():
            return
        try:
            await self.watch.async_run("push", push, user=False)
        except WatchError as err:
            _LOGGER.debug("%s: push failed (the next read sends it): %s", self.address, err)

    # ------------------------------------------------- link-wanted flag
    def _unanswered_status(self, flags: int | None) -> int | None:
        """The status change number of a flagged advertisement not yet
        answered by a read, else None."""
        if flags is None or not flags & protocol.ADVERT_STATUS_CHANGED:
            return None
        sequence = protocol.advert_status_sequence(flags)
        return None if sequence == self._status_answered else sequence

    def _last_flags(self) -> int | None:
        info = self._last_service_info
        return None if info is None else protocol.decode_advert(info.manufacturer_data)

    @callback
    def _on_advert(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        flags = protocol.decode_advert(service_info.manufacturer_data)
        if flags is None or self._stopped:
            return
        status = self._unanswered_status(flags)
        if status is None and not flags & protocol.ADVERT_LINK_WANTED:
            return
        if self._link_task is not None and not self._link_task.done():
            return
        if self.watch.connected or self.watch.busy:
            return  # a link is up or coming: the watch's request is met by it
        _LOGGER.debug(
            "%s asks for a link%s", self.address, "" if status is None else f" (status change {status})"
        )
        self._link_task = self.config_entry.async_create_background_task(
            self.hass, self._async_link_wanted(status), f"{DOMAIN} link wanted"
        )

    @callback
    def _retry_status(self) -> None:
        """At each check: a status change whose advertisement was skipped
        (busy) or whose read failed is read now. Home Assistant passes on an
        advertisement only when it changes, so it won't come again."""
        if self._stopped or not self._available or self.installing:
            return
        if self._unanswered_status(self._last_flags()) is None:
            return
        if self._status_failed_at is not None:
            wait = min(STATUS_RETRY * self._status_failures, STATUS_RETRY_MAX)
            if monotonic_time_coarse() - self._status_failed_at < wait:
                return
        info = self._last_service_info
        if info is None:
            return
        _LOGGER.debug("%s: reading a status change not read yet", self.address)
        self._on_advert(info)

    async def _async_link_wanted(self, status: int | None) -> None:
        """Link: the layout and States follow, and the watch's queued
        commands come in and get their own turns. A status change is read
        (with the sensors), which clears the watch's flag."""

        async def nothing() -> None:
            pass

        try:
            if status is not None:
                await self.watch.async_read(user=True, extra=self._weather_step)
                self._status_answered = status
                self._status_failures = 0
                self._status_failed_at = None
            else:
                await self.watch.async_run("link wanted", nothing, user=True)
        except WatchError as err:
            _LOGGER.debug("%s: couldn't answer the link-wanted flag: %s", self.address, err)
            if status is not None:
                self._status_failures += 1
                self._status_failed_at = monotonic_time_coarse()
        if status is not None:
            self.async_update_listeners()

    # ------------------------------------------------------------- reads
    def _is_due(self) -> bool:
        if self._stopped or self.hass.state is not CoreState.running or self.installing:
            return False
        if not self._available:
            return False
        if self._read_when_heard:
            return True
        if self.watch.persistent and not self.watch.connected and not self._failed_reads:
            return True
        times = [t for t in (self.watch.last_read, self._last_poll) if t is not None]
        if not times:
            return True
        wait = STALE_AFTER
        if self._failed_reads:
            wait = FAILED_READ_BACKOFF[min(self._failed_reads, len(FAILED_READ_BACKOFF)) - 1]
        return monotonic_time_coarse() - max(times) >= wait

    async def async_user_read(self) -> None:
        await self.watch.async_read(user=True)
        self.async_update_listeners()

    @callback
    def _async_check(self, _now: datetime | None = None) -> None:
        self._retry_status()
        if not self._is_due():
            return
        info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
        if info is None:
            return
        self.watch.set_ble_device(info.device)
        self._last_service_info = info
        _LOGGER.debug("%s: a read is due", self.address)
        self._debounced_poll.async_schedule_call()

    async def _background_read(self) -> None:
        lock = self.hass.data.setdefault(_BACKGROUND_READS, asyncio.Lock())
        async with lock:
            if not self._is_due():
                return
            self._read_when_heard = False
            status = self._unanswered_status(self._last_flags())
            try:
                await self.watch.async_read(extra=self._weather_step)
                if status is not None:
                    self._status_answered = status  # this read cleared the watch's flag
            except WatchError:
                self._failed_reads += 1
                wait = FAILED_READ_BACKOFF[min(self._failed_reads, len(FAILED_READ_BACKOFF)) - 1]
                _LOGGER.debug(
                    "%s: background read failed (%d in a row); next one in %g s",
                    self.address, self._failed_reads, wait,
                )
        self.async_update_listeners()

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        # Not the base class's: it writes every entity on every advertisement.
        self.watch.set_ble_device(service_info.device)
        self._last_service_info = service_info
        if not self._available:
            _LOGGER.info("%s is heard again; its entities are available", self.address)
            self._available = True
            self.async_update_listeners()
        self._on_advert(service_info)
        if self.needs_poll(service_info):
            self._debounced_poll.async_schedule_call()

    @callback
    def _async_handle_unavailable(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        _LOGGER.info("%s is no longer heard; its entities are unavailable", self.address)
        self._read_when_heard = True
        super()._async_handle_unavailable(service_info)

    def _needs_poll(
        self,
        _service_info: bluetooth.BluetoothServiceInfoBleak,
        _seconds_since_last_poll: float | None,
    ) -> bool:
        return self._is_due()

    async def _poll(self, _service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        await self._background_read()

    # ---------------------------------------------------------- firmware
    async def async_install_firmware(self, package: dfu.FirmwarePackage) -> None:
        """Install a firmware package, with its progress in
        ``firmware_progress``. Raises HomeAssistantError when it fails."""
        if self.installing:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="firmware_installing")
        self.firmware_progress = 0
        self.async_update_listeners()

        def progress(sent: int, total: int) -> None:
            percent = sent * 100 // total
            if percent != self.firmware_progress:
                self.firmware_progress = percent
                self.async_update_listeners()

        def stage(name: str, attempt: int) -> None:
            self.install_stage = (name, attempt)
            self.firmware_progress = 0  # each try starts again from the beginning
            self.async_update_listeners()

        try:
            await self.watch.async_install_firmware(
                package,
                progress,
                on_stage=stage,
            )
        except asyncio.CancelledError:
            _LOGGER.info("%s: firmware install cancelled; the watch remains on its firmware", self.address)
            raise
        except dfu.PiecesLost as err:
            _LOGGER.warning("%s: firmware install failed: %s", self.address, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_writes_timed_out",
                translation_placeholders={"tries": str(dfu.INSTALL_TRIES)},
            ) from err
        except dfu.DfuDisabled as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="firmware_updates_off"
            ) from err
        except LowBattery as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_battery_low",
                translation_placeholders={"level": str(err.level)},
            ) from err
        except (NotConnected, WatchBusy) as err:
            _LOGGER.debug("%s: firmware install: %s", self.address, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="firmware_not_connected"
            ) from err
        except (dfu.DfuError, WatchError, BleakError, TimeoutError) as err:
            _LOGGER.warning("%s: firmware install failed: %s", self.address, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_install_failed",
                translation_placeholders={"reason": str(err)},
            ) from err
        finally:
            self.firmware_progress = None
            self.install_stage = None
            self.async_update_listeners()
        _LOGGER.info("%s: firmware sent; the watch restarts into it", self.address)
        self._weather_sent = None  # the restart clears the watch's weather
        persistent_notification.async_create(
            self.hass,
            f"{package.name} was sent and {self.config_entry.title} is restarting into it. "
            "After the restart, open Settings > Firmware on the watch and tap Validate. "
            "Without that, the watch returns to the previous firmware at its next restart.",
            title="Validate the new firmware on the watch",
            notification_id=f"{DOMAIN}_{self.address}_firmware",
        )

    @callback
    def async_start_firmware_install(self, package: dfu.FirmwarePackage) -> asyncio.Task[str | None]:
        """Install a package in the background (an install from a file). The task
        ends with None, or the reason it failed, which also shows as a
        notification. Cancelling the task cancels the install."""

        async def install() -> str | None:
            try:
                await self.async_install_firmware(package)
            except HomeAssistantError as err:
                persistent_notification.async_create(
                    self.hass,
                    str(err),
                    title=f"{self.config_entry.title}: firmware not installed",
                    notification_id=f"{DOMAIN}_{self.address}_firmware",
                )
                return str(err)
            return None

        task = self.config_entry.async_create_background_task(
            self.hass, install(), f"{DOMAIN} firmware install", eager_start=True
        )
        self._firmware_task = task
        return task

    @callback
    def async_cancel_firmware_install(self) -> None:
        """Cancel an install from a file that is running."""
        task = self._firmware_task
        if task is not None and not task.done():
            task.cancel()

    # ----------------------------------------------------------- weather
    def _weather_content(self) -> tuple[Any, ...] | None:
        """The weather entity's state as the watch shows it (temperatures in
        degrees Celsius), without the forecast; None when unusable."""
        if not self.weather_entity:
            return None
        state = self.hass.states.get(self.weather_entity)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        unit = state.attributes.get("temperature_unit") or UnitOfTemperature.CELSIUS
        temperature = _celsius(state.attributes.get("temperature"), unit)
        name = str(state.attributes.get("friendly_name") or "")
        return (state.state, temperature, name, unit)

    async def _weather_forecast(self, unit: str) -> list[tuple[float | None, float | None, str | None]]:
        """Up to 5 days of low, high and condition; empty when the entity
        gives no daily forecast."""
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {ATTR_ENTITY_ID: self.weather_entity, "type": "daily"},
                blocking=True,
                return_response=True,
            )
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.debug("%s: no daily forecast from %s: %s", self.address, self.weather_entity, err)
            return []
        days: list[Any] = []
        entity = response.get(self.weather_entity or "") if isinstance(response, dict) else None
        if isinstance(entity, dict):
            found = entity.get("forecast")
            if isinstance(found, list):
                days = found
        forecast: list[tuple[float | None, float | None, str | None]] = []
        for day in days[:5]:
            if not isinstance(day, dict):
                continue
            condition = day.get("condition")
            forecast.append(
                (
                    _celsius(day.get("templow"), unit),
                    _celsius(day.get("temperature"), unit),
                    condition if isinstance(condition, str) else None,
                )
            )
        return forecast

    def _weather_due(self, content: tuple[Any, ...] | None) -> bool:
        if content is None:
            return False
        status = self.watch.status
        if status is not None and status.no_weather and status is not self._weather_sent_status:
            return True  # the watch restarted or its weather ran out: send it again
        if content != self._weather_sent or self._weather_sent_at is None:
            return True
        return monotonic_time_coarse() - self._weather_sent_at >= WEATHER_RESEND

    async def _weather_messages(self, content: tuple[Any, ...]) -> list[bytes]:
        condition, temperature, name, unit = content
        forecast = await self._weather_forecast(unit)
        # The watch keeps local time: the timestamp is local wall time as if UTC.
        now = dt_util.now()
        timestamp = int(now.replace(tzinfo=dt_util.UTC).timestamp())
        low, high = (forecast[0][0], forecast[0][1]) if forecast else (temperature, temperature)
        messages = [protocol.encode_current_weather(timestamp, temperature, low, high, name, condition)]
        if forecast:
            messages.append(protocol.encode_forecast(timestamp, forecast))
        return messages

    async def _weather_step(self) -> None:
        """At the end of a read: the weather, if it changed or is due again."""
        content = self._weather_content()
        if not self._weather_due(content):
            return
        assert content is not None
        try:
            await self.watch.write_weather(await self._weather_messages(content))
        except WatchError as err:
            _LOGGER.debug("%s: couldn't send the weather: %s", self.address, err)
            return
        self._weather_sent = content
        self._weather_sent_at = monotonic_time_coarse()
        # Sent since this status: a status saying "no weather" from before the
        # send doesn't ask for it again.
        self._weather_sent_status = self.watch.status

    @callback
    def _on_weather_change(self, _event: Event[EventStateChangedData] | None) -> None:
        """The weather entity changed: send it now, if the watch is heard."""
        if self._stopped or self.installing or self.hass.state is not CoreState.running:
            return
        if self._weather_task is not None and not self._weather_task.done():
            return
        if not self.watch.connected and not self._available:
            return  # the next read sends it
        if not self._weather_due(self._weather_content()):
            return
        self._weather_task = self.config_entry.async_create_background_task(
            self.hass, self._async_send_weather(), f"{DOMAIN} weather"
        )

    async def _async_send_weather(self) -> None:
        async def send() -> None:
            await self._weather_step()

        try:
            await self.watch.async_run("weather", send, user=False)
        except WatchError as err:
            _LOGGER.debug("%s: weather not sent (the next read sends it): %s", self.address, err)


def _celsius(value: Any, unit: str) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if unit == UnitOfTemperature.CELSIUS:
        return number
    return TemperatureConverter.convert(number, unit, UnitOfTemperature.CELSIUS)
