"""Notifications on the watch: messages sent to this entity (in an automation
or script) go to the watch's Alert Notification service, stock InfiniTime
too. The watch keeps 100 bytes: the title, then the message."""
from __future__ import annotations

from homeassistant.components.notify import NotifyEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import InfiniTimeConfigEntry
from .const import DOMAIN
from .entity import InfiniTimeEntity
from .aioinfinitime.watch import WatchError

PARALLEL_UPDATES = 0

DEFAULT_TITLE = "Home Assistant"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: InfiniTimeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([WatchNotify(entry.runtime_data)])


class WatchNotify(InfiniTimeEntity, NotifyEntity):
    _key = "notify"
    _attr_translation_key = "watch_message"  # "Watch message": what it's for

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        try:
            await self.coordinator.watch.async_send_notification(title or DEFAULT_TITLE, message)
        except WatchError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_reachable",
                translation_placeholders={"reason": str(err)},
            ) from err
