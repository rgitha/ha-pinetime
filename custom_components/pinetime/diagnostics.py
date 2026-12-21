"""Diagnostics download: what the integration knows about one watch."""
from __future__ import annotations

from dataclasses import asdict
from time import monotonic
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant

from . import InfiniTimeConfigEntry

TO_REDACT = {CONF_ADDRESS, "title"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: InfiniTimeConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    watch = coordinator.watch
    info = bluetooth.async_last_service_info(hass, watch.address, connectable=True)
    layout = coordinator.layout()
    return {
        "entry": async_redact_data(
            {"title": entry.title, "data": dict(entry.data), "options": dict(entry.options)},
            TO_REDACT,
        ),
        "persistent": watch.persistent,
        "connected": watch.connected,
        "heard": coordinator.route_available,
        "exchange_ok": watch.exchange_ok,
        "info": None if watch.info is None else asdict(watch.info),
        "layout_id_held": None if watch.layout_id is None else f"{watch.layout_id:08x}",
        "layout_id_wanted": None if layout is None else f"{layout.layout_id:08x}",
        "app_open": watch.app_open,
        "page_shown": watch.page_shown,
        "sensors": asdict(watch.sensors),
        "seconds_since_read": None if watch.last_read is None else round(monotonic() - watch.last_read),
        "status": None if watch.status is None else asdict(watch.status),
        "status_at": None if watch.status_at is None else watch.status_at.isoformat(),
        "failed_status_reads": watch.failed_status_reads,
        "failed_reads": coordinator.failed_reads,
        "services_stale": watch.services_stale,
        "firmware_version": watch.firmware_version,
        "firmware_progress": coordinator.firmware_progress,
        "last_command": coordinator.last_command,
        "advertisement": None if info is None else {
            "rssi": info.rssi,
            "source": info.source,
            "manufacturer_data": {str(k): v.hex() for k, v in info.manufacturer_data.items()},
        },
    }
