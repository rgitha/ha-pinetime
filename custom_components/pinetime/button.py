"""Find my watch: the watch vibrates and shows an alert (its Immediate Alert
service, stock InfiniTime too)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import InfiniTimeConfigEntry
from .const import DOMAIN
from .entity import InfiniTimeEntity
from .aioinfinitime.watch import WatchError

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: InfiniTimeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([FindWatch(entry.runtime_data)])


class FindWatch(InfiniTimeEntity, ButtonEntity):
    _key = "find_watch"
    _attr_translation_key = "find_watch"

    async def async_press(self) -> None:
        try:
            await self.coordinator.watch.async_alert()
        except WatchError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_reachable",
                translation_placeholders={"reason": str(err)},
            ) from err
