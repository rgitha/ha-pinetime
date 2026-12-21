"""Battery, heart rate and today's steps, from InfiniTime's stock services,
read with each read of the watch; and (InfiniTime HA) battery voltage, the
notification setting and the next alarm, from the watch's Status."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfElectricPotential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import InfiniTimeConfigEntry
from .coordinator import InfiniTimeCoordinator
from .entity import InfiniTimeEntity
from .aioinfinitime.protocol import NOTIFICATION_MODES
from .aioinfinitime.watch import InfiniTimeWatch, Sensors

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class WatchSensorDescription(SensorEntityDescription):
    value: Callable[[Sensors], int | None]


SENSORS: tuple[WatchSensorDescription, ...] = (
    WatchSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda s: s.battery,
    ),
    WatchSensorDescription(
        key="heart_rate",
        translation_key="heart_rate",
        native_unit_of_measurement="bpm",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda s: s.heart_rate,  # None while not measured
    ),
    WatchSensorDescription(
        key="steps",
        translation_key="steps",
        native_unit_of_measurement="steps",
        state_class=SensorStateClass.TOTAL_INCREASING,  # starts again at midnight
        value=lambda s: s.steps,
    ),
)


def _next_alarm(watch: InfiniTimeWatch) -> datetime | None:
    status = watch.status
    if status is None or status.seconds_to_alarm is None or watch.status_at is None:
        return None
    return (watch.status_at + timedelta(seconds=status.seconds_to_alarm)).replace(microsecond=0)


@dataclass(frozen=True, kw_only=True)
class StatusSensorDescription(SensorEntityDescription):
    value: Callable[[InfiniTimeWatch], float | str | datetime | None]


STATUS_SENSORS: tuple[StatusSensorDescription, ...] = (
    StatusSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda w: None if w.status is None or w.status.battery_mv is None else w.status.battery_mv / 1000,
    ),
    StatusSensorDescription(
        key="notification_mode",
        translation_key="notification_mode",
        device_class=SensorDeviceClass.ENUM,
        options=list(NOTIFICATION_MODES),
        value=lambda w: None if w.status is None else w.status.notification_mode,
    ),
    StatusSensorDescription(
        key="next_alarm",
        translation_key="next_alarm",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=_next_alarm,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: InfiniTimeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [WatchSensor(coordinator, description) for description in SENSORS]
    if coordinator.ha_control_mode:
        entities += [StatusSensor(coordinator, description) for description in STATUS_SENSORS]
    async_add_entities(entities)


class WatchSensor(InfiniTimeEntity, SensorEntity):
    entity_description: WatchSensorDescription

    def __init__(self, coordinator: InfiniTimeCoordinator, description: WatchSensorDescription) -> None:
        self._key = description.key
        self.entity_description = description
        super().__init__(coordinator)

    @property
    def native_value(self) -> int | None:
        if self.coordinator.watch.last_read is None:
            return None
        return self.entity_description.value(self.coordinator.watch.sensors)


class StatusSensor(InfiniTimeEntity, SensorEntity):
    """A value from the watch's Status (unknown until read; firmware before
    1.16.0.6 reports none)."""

    entity_description: StatusSensorDescription

    def __init__(self, coordinator: InfiniTimeCoordinator, description: StatusSensorDescription) -> None:
        self._key = description.key
        self.entity_description = description
        super().__init__(coordinator)

    @property
    def native_value(self) -> float | str | datetime | None:
        return self.entity_description.value(self.coordinator.watch)
