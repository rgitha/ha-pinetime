"""Connection status, and (InfiniTime HA) charging, on the charger, firmware
validated and alarm ringing, from the watch's Status."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import InfiniTimeConfigEntry
from .aioinfinitime.protocol import Status
from .coordinator import InfiniTimeCoordinator
from .entity import InfiniTimeEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class StatusBinarySensorDescription(BinarySensorEntityDescription):
    value: Callable[[Status], bool]


STATUS_SENSORS: tuple[StatusBinarySensorDescription, ...] = (
    StatusBinarySensorDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value=lambda s: s.charging,
    ),
    StatusBinarySensorDescription(
        key="power_present",
        translation_key="power_present",
        device_class=BinarySensorDeviceClass.PLUG,
        value=lambda s: s.power_present,
    ),
    StatusBinarySensorDescription(
        key="firmware_validated",
        translation_key="firmware_validated",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s: s.validated,
    ),
    StatusBinarySensorDescription(
        key="alarm_ringing",
        translation_key="alarm_ringing",
        value=lambda s: s.alarm_ringing,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: InfiniTimeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [ConnectionStatus(coordinator)]
    if coordinator.ha_control_mode:
        entities += [StatusBinarySensor(coordinator, d) for d in STATUS_SENSORS]
    async_add_entities(entities)


class ConnectionStatus(InfiniTimeEntity, BinarySensorEntity):
    """OK / Unreachable. Unreachable only on real trouble: the last exchange
    failed, or the watch isn't heard. Connect on demand closes the link after
    every exchange, so the link itself says nothing about the watch."""

    _key = "connection_status"
    _attr_translation_key = "connection_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return True  # it reports the watch not being heard too

    @property
    def is_on(self) -> bool:
        return self.coordinator.reachable


class StatusBinarySensor(InfiniTimeEntity, BinarySensorEntity):
    """A flag from the watch's Status (unknown until read; firmware before
    1.16.0.6 reports none)."""

    entity_description: StatusBinarySensorDescription

    def __init__(self, coordinator: InfiniTimeCoordinator, description: StatusBinarySensorDescription) -> None:
        self._key = description.key
        self.entity_description = description
        super().__init__(coordinator)

    @property
    def is_on(self) -> bool | None:
        status = self.coordinator.watch.status
        return None if status is None else self.entity_description.value(status)
