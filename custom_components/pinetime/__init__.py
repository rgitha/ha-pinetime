"""Two-way control of Home Assistant from a PineTime running InfiniTime with
the HA Control app."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .aioinfinitime.watch import InfiniTimeWatch
from .const import (
    CONF_FIRMWARE,
    CONF_HA_CONTROL,
    CONF_PERSISTENT,
    DOMAIN,
    HEARD_RECENTLY,
)
from .coordinator import InfiniTimeCoordinator

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NOTIFY,
    Platform.SENSOR,
    Platform.UPDATE,
]

type InfiniTimeConfigEntry = ConfigEntry[InfiniTimeCoordinator]

_OLD_START_PAGE = "start_page"  # a setting of earlier versions

# Entities only InfiniTime HA has (by unique ID suffix): removed while the
# watch runs stock InfiniTime, so they don't linger as unavailable.
HA_CONTROL_KEYS = (
    "charging",
    "power_present",
    "firmware_validated",
    "alarm_ringing",
    "battery_voltage",
    "notification_mode",
    "next_alarm",
)


async def async_setup_entry(hass: HomeAssistant, entry: InfiniTimeConfigEntry) -> bool:
    address: str = entry.data[CONF_ADDRESS]
    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="not_found",
            translation_placeholders={"address": address},
        )

    def heard_recently() -> str | None:
        """The adapter or proxy that heard the watch recently, if any."""
        last = bluetooth.async_last_service_info(hass, address, connectable=True)
        if last is None or monotonic_time_coarse() - last.time > HEARD_RECENTLY:
            return None
        scanner = bluetooth.async_scanner_by_source(hass, last.source)
        return getattr(scanner, "name", None) or last.source

    _remove_start_page(hass, entry)
    if not entry.data.get(CONF_HA_CONTROL, True):
        registry = er.async_get(hass)
        for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
            if registered.unique_id in {f"{address}_{key}" for key in HA_CONTROL_KEYS}:
                registry.async_remove(registered.entity_id)

    coordinator: InfiniTimeCoordinator | None = None

    watch = InfiniTimeWatch(
        ble_device,
        persistent=entry.options.get(CONF_PERSISTENT, False),
        heard_recently=heard_recently,
        layout=lambda: coordinator.layout() if coordinator is not None else None,
        states=lambda: coordinator.states() if coordinator is not None else {},
        local_now=dt_util.now,
    )
    coordinator = InfiniTimeCoordinator(hass, entry, watch)
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(coordinator.async_start())
    return True


async def async_unload_entry(hass: HomeAssistant, entry: InfiniTimeConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = entry.runtime_data
        coordinator.async_stop_reads()
        await coordinator.watch.async_shutdown()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Offer the watch again straight away."""
    bluetooth.async_rediscover_address(hass, entry.data[CONF_ADDRESS])


def _remove_start_page(hass: HomeAssistant, entry: InfiniTimeConfigEntry) -> None:
    """The Start page setting is gone (the watch opens on the first page):
    drop it from older entries, with its entity."""
    if _OLD_START_PAGE in entry.options:
        hass.config_entries.async_update_entry(
            entry, options={k: v for k, v in entry.options.items() if k != _OLD_START_PAGE}
        )
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        Platform.SELECT, DOMAIN, f"{entry.data[CONF_ADDRESS]}_{_OLD_START_PAGE}"
    )
    if entity_id is not None:
        registry.async_remove(entity_id)


def _without_firmware_source(options: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in options.items() if key != CONF_FIRMWARE}


async def _async_update_listener(hass: HomeAssistant, entry: InfiniTimeConfigEntry) -> None:
    """Watch settings saved: reload. The firmware update source alone takes
    effect without a reload (it is saved right after an install from a file,
    while the watch restarts). A change to the entry's data alone (the
    firmware kind a link found) reloads on its own, once the link is idle."""
    coordinator = entry.runtime_data
    loaded = coordinator.loaded_options
    if _without_firmware_source(entry.options) != _without_firmware_source(loaded):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    if entry.options.get(CONF_FIRMWARE) != loaded.get(CONF_FIRMWARE):
        coordinator.loaded_options = dict(entry.options)
        coordinator.async_firmware_source_changed()
