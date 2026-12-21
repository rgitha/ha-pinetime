"""How a watch button's action shows in Home Assistant's activity."""

from collections.abc import Callable
from typing import Any

from homeassistant.components.logbook import LOGBOOK_ENTRY_MESSAGE, LOGBOOK_ENTRY_NAME
from homeassistant.core import Event, HomeAssistant, callback

from .const import DOMAIN, EVENT_WATCH_ACTION


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, Any]]], None],
) -> None:
    """The watch, by its name, as what made the change ("Set fan speed on Renesa")."""

    @callback
    def async_describe_watch_action(event: Event) -> dict[str, Any]:
        data = event.data
        return {
            LOGBOOK_ENTRY_NAME: data.get("name") or "PineTime",
            LOGBOOK_ENTRY_MESSAGE: f"{data.get('action', 'Use')} on {data.get('entity_name', '')}".strip(),
        }

    async_describe_event(DOMAIN, EVENT_WATCH_ACTION, async_describe_watch_action)
