"""Base entity for a watch."""
from __future__ import annotations

from homeassistant.components.bluetooth.passive_update_coordinator import (
    PassiveBluetoothCoordinatorEntity,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo

from .const import DOMAIN
from .coordinator import InfiniTimeCoordinator


class InfiniTimeEntity(PassiveBluetoothCoordinatorEntity[InfiniTimeCoordinator]):  # type: ignore[type-var]
    """An entity of one watch. Available while the watch is heard or linked;
    values not read yet show as unknown."""

    _attr_has_entity_name = True
    _key: str

    def __init__(self, coordinator: InfiniTimeCoordinator) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        address: str = entry.data[CONF_ADDRESS]
        self._attr_unique_id = f"{address}_{self._key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            connections={(CONNECTION_BLUETOOTH, address)},
            manufacturer="PINE64",
            model="PineTime",
            name=entry.title,
        )

    @property
    def available(self) -> bool:
        return self.coordinator.route_available or self.coordinator.watch.connected
