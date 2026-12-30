"""Firmware: the installed version, as read from the watch, and the latest
release of the firmware chosen in Configure (InfiniTime HA or InfiniTime, see
releases.py), installed over the watch's DFU service.

A release of the other kind than the watch runs (InfiniTime on an InfiniTime
HA watch, or the other way round) is offered whatever its version number;
the same kind is offered only when newer.

An install from a file (Configure > Install firmware from a file) shows its
progress here too.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from . import InfiniTimeConfigEntry
from .aioinfinitime.dfu import InvalidPackage, parse_package
from .const import (
    CONF_FIRMWARE,
    DOMAIN,
    FIRMWARE_HA,
    FIRMWARE_NAMES,
    FIRMWARE_STOCK,
    RELEASE_CHECK_INTERVAL,
)
from .coordinator import InfiniTimeCoordinator
from .entity import InfiniTimeEntity
from .releases import Release, ReleaseError, async_download, async_latest_release

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

VALIDATE_NOTE = (
    "After the watch restarts, open Settings > Firmware on the watch and tap Validate. "
    "Until then the watch goes back to the old firmware at its next restart."
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: InfiniTimeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([FirmwareUpdate(entry.runtime_data)])


class FirmwareUpdate(InfiniTimeEntity, UpdateEntity):
    _key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS

    def __init__(self, coordinator: InfiniTimeCoordinator) -> None:
        super().__init__(coordinator)
        self._release: Release | None = None

    @property
    def _source(self) -> str:
        """The firmware chosen in Configure, read as it is now (a change
        takes effect without a reload)."""
        return str(self.coordinator.config_entry.options.get(CONF_FIRMWARE, FIRMWARE_HA))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_firmware_source_listener(self._on_source_changed))
        self.async_on_remove(self.coordinator.async_add_release_listener(self._on_release_found))
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_check_release, timedelta(seconds=RELEASE_CHECK_INTERVAL)
            )
        )
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self._async_check_release(), f"{DOMAIN} release check"
        )

    @callback
    def _on_source_changed(self) -> None:
        """Another firmware chosen: forget the other one's release and look
        up the new one's."""
        self._release = None
        self.async_write_ha_state()
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self._async_check_release(), f"{DOMAIN} release check"
        )

    @callback
    def _on_release_found(self, source: str, release: Release | None) -> None:
        """The Watch firmware dialog looked up the latest release: shown here
        too, so the two agree."""
        if source != self._source:
            return
        self._release = release
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """The Update entity action: look for a new release now."""
        await self._async_check_release()

    async def _async_check_release(self, _now: datetime | None = None) -> None:
        source = self._source
        try:
            release = await async_latest_release(self.hass, source)
        except ReleaseError as err:
            _LOGGER.debug("%s", err)  # keep the last release known
            return
        if source != self._source:
            return  # chosen again meanwhile: that look-up answers
        self._release = release
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return super().available or self.coordinator.installing

    @property
    def _running(self) -> str:
        """The kind of firmware the watch runs, as last linked."""
        return FIRMWARE_HA if self.coordinator.ha_control else FIRMWARE_STOCK

    @property
    def title(self) -> str:
        return FIRMWARE_NAMES[self._source]

    @property
    def release_summary(self) -> str:
        release = self._release
        if release is None:
            return VALIDATE_NOTE
        if release.source == FIRMWARE_HA:
            name = f"InfiniTime HA {release.version}"
            if release.base:
                name += f" (based on InfiniTime {release.base})"
        else:
            name = f"InfiniTime {release.version}"
        lines = [name + "."]
        if release.source != self._running:
            lines.append(
                "Switches to InfiniTime and removes HA Control: the tiles stop working."
                if release.source == FIRMWARE_STOCK
                else "Switches to InfiniTime HA, which adds HA Control and its tiles."
            )
        lines.append(VALIDATE_NOTE)
        return " ".join(lines)

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """The other kind of firmware is offered whatever its number."""
        if self._release is not None and self._release.source != self._running:
            return True
        return super().version_is_newer(latest_version, installed_version)

    @property
    def installed_version(self) -> str | None:
        return self.coordinator.watch.firmware_version

    @property
    def latest_version(self) -> str | None:
        """The latest release; the installed version while there is none, so
        the entity reads Up to date (not Unknown) and shows an install's
        progress."""
        if self._release is not None:
            return self._release.version
        return self.installed_version

    @property
    def release_url(self) -> str | None:
        return self._release.url if self._release is not None else None

    @property
    def in_progress(self) -> bool:
        return self.coordinator.installing

    @property
    def update_percentage(self) -> int | None:
        return self.coordinator.firmware_progress

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        release = self._release
        if release is None or (version is not None and version != release.version):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_version_unavailable",
                translation_placeholders={"version": version or ""},
            )
        try:
            data = await async_download(self.hass, release)
            package = await self.hass.async_add_executor_job(parse_package, data)
        except ReleaseError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_download_failed",
                translation_placeholders={"reason": str(err)},
            ) from err
        except InvalidPackage as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_invalid",
                translation_placeholders={"reason": str(err)},
            ) from err
        await self.coordinator.async_install_firmware(package)
