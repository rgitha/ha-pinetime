"""Config flow: add a watch found over Bluetooth, picked from a list, or
entered by its Bluetooth address; and Configure, for Stay connected and the
watch's pages.

Configure opens a menu: Watch settings (Stay connected and the pages), or
Install firmware from a file: an InfiniTime DFU zip, checked, then sent to the
watch, with the receipt window and connection interval set for that install.
The dialog shows the progress and ends with the result or the error. Closing
the dialog cancels the install.

Every way in ends in the same step, Stay connected, then a check: Home
Assistant connects once, reads the watch's Info and hears its Hello. A watch
without the HA Control firmware is refused there.

A watch is identified by its Bluetooth address.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
from typing import Any

from bleak.exc import BleakError
import probatio as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
    async_last_service_info,
)
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    FileSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    FileSelectorConfig,
    ObjectSelector,
    ObjectSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .aioinfinitime import protocol
from .const import (
    CONF_FIRMWARE,
    CONF_HA_CONTROL,
    CONF_PAGES,
    CONF_PAGE_AREAS,
    CONF_PAGE_ENTITIES,
    CONF_PAGE_NAME,
    CONF_PERSISTENT,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    FIRMWARE_HA,
    FIRMWARE_NAMES,
    FIRMWARE_STOCK,
    TILE_DOMAINS,
)
from .aioinfinitime.dfu import (
    INSTALL_INTERVAL,
    INSTALL_INTERVAL_MAX,
    INSTALL_INTERVAL_MIN,
    INSTALL_TRIES,
    RECEIPT_EVERY_MAX,
    InvalidPackage,
    parse_package,
)
from .releases import MAX_DOWNLOAD, ReleaseError, async_latest_release
from .aioinfinitime.watch import InfiniTimeWatch, UnsupportedWatch, WatchError

_LOGGER = logging.getLogger(__name__)

TITLE = "PineTime"
# The discovery card's name: unlike TITLE, so HA shows it on its own line
# under the integration's name, with the address's last two bytes to tell
# two watches apart.
DISCOVERED_NAME = "PineTime Watch"
# The Select watch form's fields: a watch found, or Other and an address.
CONF_DEVICE = "device"
OTHER = "other"
# Lines of their own in the Select watch form's text.
_IGNORED_NOTE = "\n\nNote: some watches are set as ignored in the Devices & Services menu"
_NO_WATCHES_NOTE = "\n\nNo watches found nearby: enter a Bluetooth address below."
_MAC_RE = re.compile(r"([0-9a-f]{2}:){5}[0-9a-f]{2}")


@dataclass
class _Found:
    """A watch heard advertising."""

    info: BluetoothServiceInfoBleak

    @property
    def unique_id(self) -> str:
        return format_mac(self.info.address)

    @property
    def label(self) -> str:
        """"PineTime (C7:2A:..)": the address tells two watches apart. The
        advertised name isn't used: stock InfiniTime sends it in the scan
        response, which a passive scan never gets."""
        return f"{TITLE} ({self.info.address})"

    @property
    def discovered_name(self) -> str:
        """"PineTime Watch (A0:92)": the discovery card's name."""
        return f"{DISCOVERED_NAME} ({self.info.address[-5:].upper()})"


def _is_watch(info: BluetoothServiceInfoBleak) -> bool:
    """InfiniTime HA (HA Control's manufacturer data), or stock InfiniTime
    by its name (sent in the scan response, so an active scan is needed)."""
    return protocol.decode_advert(info.manufacturer_data) is not None or (
        info.name or ""
    ).startswith("InfiniTime")


def _persistent_schema(persistent: bool) -> vol.Schema:
    return vol.Schema({vol.Required(CONF_PERSISTENT, default=persistent): bool})


def _pages_selector() -> ObjectSelector:
    """The page list: Home Assistant's list editor, one item per page with a
    name, whether its buttons show their areas, and up to 4 entities (the
    tiles, in picker order)."""
    return ObjectSelector(
        ObjectSelectorConfig(
            fields={
                CONF_PAGE_NAME: {"selector": TextSelector(), "required": True, "label": "Page name"},
                CONF_PAGE_AREAS: {
                    "selector": BooleanSelector(),
                    "required": False,
                    "default": False,
                    "label": "Display area names",
                },
                CONF_PAGE_ENTITIES: {
                    "selector": EntitySelector(
                        EntitySelectorConfig(domain=TILE_DOMAINS, multiple=True, reorder=True)
                    ),
                    "required": True,
                    "label": "Entity buttons (up to 4)",
                },
            },
            multiple=True,
            label_field=CONF_PAGE_NAME,
            translation_key=CONF_PAGES,
        )
    )


def _validate_pages(pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    """The pages as saved (names trimmed), or an error key."""
    if len(pages) > protocol.MAX_PAGES:
        return pages, "too_many_pages"
    cleaned: list[dict[str, Any]] = []
    for page in pages:
        name = str(page.get(CONF_PAGE_NAME) or "").strip()
        entities = list(page.get(CONF_PAGE_ENTITIES) or [])
        if not name:
            return pages, "page_name_missing"
        if len(name.encode()) > protocol.MAX_PAGE_NAME_BYTES:
            return pages, "page_name_too_long"
        if not entities:
            return pages, "page_empty"
        if len(entities) > protocol.TILES_PER_PAGE:
            return pages, "too_many_entities"
        cleaned.append(
            {CONF_PAGE_NAME: name, CONF_PAGE_AREAS: bool(page.get(CONF_PAGE_AREAS)), CONF_PAGE_ENTITIES: entities}
        )
    return cleaned, None


class InfiniTimeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add one watch per entry."""

    VERSION = 1

    def __init__(self) -> None:
        self._found: _Found | None = None
        self._listed: dict[str, _Found] = {}
        self._form_values: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> InfiniTimeOptionsFlow:
        return InfiniTimeOptionsFlow()

    # --- Discovered watches

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """A watch Home Assistant heard advertising (not one set up or
        ignored): InfiniTime HA, or stock InfiniTime by its name."""
        if not _is_watch(discovery_info):
            return self.async_abort(reason="not_supported")
        found = _Found(discovery_info)
        await self.async_set_unique_id(found.unique_id)
        self._abort_if_unique_id_configured()
        self._found = found
        self.context["title_placeholders"] = {"name": found.discovered_name}
        return await self.async_step_settings()

    # --- Add integration: the Select watch form

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A watch found nearby, or Other and its address."""
        if user_input is not None:
            self._form_values = dict(user_input)
            choice = user_input.get(CONF_DEVICE, OTHER)
            found: _Found | None
            if choice == OTHER:
                # format_mac returns anything it can't parse unchanged.
                address = format_mac(str(user_input.get(CONF_ADDRESS, "")).strip())
                if not _MAC_RE.fullmatch(address):
                    return self._show_user_form({CONF_ADDRESS: "invalid_address"})
                info = async_last_service_info(self.hass, address.upper(), connectable=True)
                if info is None:
                    return self._show_user_form({CONF_ADDRESS: "not_found"})
                found = _Found(info)
            elif (found := self._listed.get(choice)) is None:
                return self._show_user_form()  # no longer heard: show the list again
            # An ignored watch entered by address is set up: Home Assistant
            # replaces the ignored entry. A watch that is set up stops here.
            await self.async_set_unique_id(found.unique_id, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._found = found
            self._form_values = {}
            return await self.async_step_settings()
        return self._show_user_form()

    def _selectable(self) -> tuple[list[_Found], bool]:
        """Watches heard that aren't set up, ignored or already waiting under
        Discovered; and whether any ignored one is heard (for the note)."""
        configured = self._async_current_ids(include_ignore=False)
        ignored = self._async_current_ids() - configured
        waiting = {
            flow["context"].get("unique_id")
            for flow in self._async_in_progress(include_uninitialized=True)
        }
        watches: list[_Found] = []
        ignored_heard = False
        for info in async_discovered_service_info(self.hass, connectable=True):
            if not _is_watch(info):
                continue
            found = _Found(info)
            if found.unique_id in ignored:
                ignored_heard = True
            elif found.unique_id not in configured and found.unique_id not in waiting:
                watches.append(found)
        return watches, ignored_heard

    def _show_user_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        """The list (when there are watches) and the address, keeping what was
        picked or entered before an error."""
        watches, ignored_heard = self._selectable()
        self._listed = {found.unique_id: found for found in watches}
        previous = self._form_values
        schema: dict[Any, Any] = {}
        if watches:
            options = [
                SelectOptionDict(value=found.unique_id, label=found.label) for found in watches
            ]
            options.append(SelectOptionDict(value=OTHER, label="Other (enter Bluetooth address below)"))
            default = previous.get(CONF_DEVICE)
            if default not in {option["value"] for option in options}:
                # Picked already when there's only one watch.
                default = watches[0].unique_id if len(watches) == 1 else None
            key = vol.Required(CONF_DEVICE, default=default) if default else vol.Required(CONF_DEVICE)
            schema[key] = SelectSelector(
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
            )
        schema[
            vol.Optional(CONF_ADDRESS, description={"suggested_value": previous.get(CONF_ADDRESS)})
        ] = TextSelector()
        notes = (_IGNORED_NOTE if ignored_heard else "") + ("" if watches else _NO_WATCHES_NOTE)
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(schema),
            description_placeholders={"ignored_note": notes},
            errors=errors or {},
        )

    # --- Stay connected, then the check

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._found is not None
        if user_input is not None:
            persistent = user_input[CONF_PERSISTENT]
            error, ha_control = await self._async_check()
            if error:
                return self._show_settings_form(persistent, {"base": error})
            return self.async_create_entry(
                title=TITLE,
                data={CONF_ADDRESS: self._found.info.address, CONF_HA_CONTROL: ha_control},
                options={CONF_PERSISTENT: persistent, CONF_PAGES: []},
            )
        return self._show_settings_form(False)

    def _show_settings_form(
        self, persistent: bool, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        assert self._found is not None
        return self.async_show_form(
            step_id="settings",
            data_schema=_persistent_schema(persistent),
            description_placeholders={"device": self._found.label},
            errors=errors or {},
        )

    async def _async_check(self) -> tuple[str | None, bool]:
        """Connect once (and hear the watch's Hello, with HA Control): an
        error key or None, and whether the watch has HA Control."""
        assert self._found is not None
        info = async_last_service_info(self.hass, self._found.info.address, connectable=True)
        if info is None:
            return "not_found_bluetooth", False
        watch = InfiniTimeWatch(info.device)
        try:
            await watch.async_check()
        except UnsupportedWatch:
            return "not_supported", False
        except (WatchError, BleakError, TimeoutError):
            _LOGGER.debug("Could not set up a link to %s", info.address, exc_info=True)
            return "cannot_connect", False
        except Exception:
            _LOGGER.exception("Unexpected error checking %s", info.address)
            return "unknown", False
        finally:
            await watch.async_shutdown()
        return None, bool(watch.ha_control)


CONF_FILE = "file"
CONF_RECEIPT_EVERY = "receipt_every"
CONF_INTERVAL = "interval"


def _read_upload(hass: HomeAssistant, file_id: str) -> bytes:
    with process_uploaded_file(hass, file_id) as path:
        if path.stat().st_size > MAX_DOWNLOAD:
            raise InvalidPackage("the file is too big for a DFU zip")
        return path.read_bytes()


class InfiniTimeOptionsFlow(OptionsFlow):
    """Configure: a menu of Buttons (InfiniTime HA only), Weather, Connection
    and Watch firmware, each one dialog."""

    _install: asyncio.Task[str | None] | None = None  # the coordinator's install task
    _waiter: asyncio.Task[None] | None = None  # this dialog's wait for the install's next stage
    _stage: tuple[str, int] | None = None  # the install stage the dialog shows
    _package_name = ""
    _firmware_after: str | None = None  # the update source to save once a file install ends

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        menu = ["weather", "connection", "firmware"]
        if self._ha_control:
            menu.insert(0, "buttons")
        return self.async_show_menu(step_id="init", menu_options=menu)

    @property
    def _ha_control(self) -> bool:
        """The watch runs InfiniTime HA (as the last link found, or as set up)."""
        entry = self.config_entry
        if entry.state is ConfigEntryState.LOADED:
            return bool(entry.runtime_data.ha_control)
        return bool(entry.data.get(CONF_HA_CONTROL, True))

    async def _save(self, **changes: Any) -> ConfigFlowResult:
        """Save the dialog's setting, then back to the menu (closed with X)."""
        options = {**self.config_entry.options, **changes}
        self.hass.config_entries.async_update_entry(
            self.config_entry, options={k: v for k, v in options.items() if v is not None}
        )
        return await self.async_step_init()

    # ------------------------------------------------------------ settings
    async def async_step_buttons(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The buttons pages. Saving reloads the watch."""
        errors: dict[str, str] = {}
        pages: list[dict[str, Any]] = list(self.config_entry.options.get(CONF_PAGES, []))
        if user_input is not None:
            pages, error = _validate_pages(list(user_input.get(CONF_PAGES) or []))
            if error is None:
                return await self._save(**{CONF_PAGES: pages})
            errors[CONF_PAGES] = error
        return self.async_show_form(
            step_id="buttons",
            data_schema=vol.Schema({vol.Optional(CONF_PAGES, default=pages): _pages_selector()}),
            errors=errors,
        )

    async def async_step_weather(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._save(**{CONF_WEATHER_ENTITY: user_input.get(CONF_WEATHER_ENTITY) or None})
        weather = self.config_entry.options.get(CONF_WEATHER_ENTITY) or None
        return self.async_show_form(
            step_id="weather",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_WEATHER_ENTITY, description={"suggested_value": weather}
                    ): EntitySelector(EntitySelectorConfig(domain="weather")),
                }
            ),
        )

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._save(**{CONF_PERSISTENT: user_input[CONF_PERSISTENT]})
        persistent = bool(self.config_entry.options.get(CONF_PERSISTENT, False))
        return self.async_show_form(step_id="connection", data_schema=_persistent_schema(persistent))

    # ------------------------------------------------------------ firmware
    def _on_the_watch(self) -> str:
        """What the watch runs: "InfiniTime HA 1.16.0.8", as last read, or as
        the device page has it while this load hasn't read it yet."""
        entry = self.config_entry
        version = entry.runtime_data.watch.firmware_version if entry.state is ConfigEntryState.LOADED else None
        if version is None:
            device = dr.async_get(self.hass).async_get_device(identifiers={(DOMAIN, entry.data[CONF_ADDRESS])})
            version = device.sw_version if device is not None else None
        name = FIRMWARE_NAMES[FIRMWARE_HA if self._ha_control else FIRMWARE_STOCK]
        return f"{name} {version}" if version else f"{name} (version not read yet)"

    async def _firmware_options(self) -> list[SelectOptionDict]:
        """InfiniTime HA and stock InfiniTime, each with its latest release, as
        "InfiniTime HA (1.16.2 based on InfiniTime 1.16.1+)" and
        "Stock InfiniTime (1.16.1)"."""
        options: list[SelectOptionDict] = []
        for source in (FIRMWARE_HA, FIRMWARE_STOCK):
            label = FIRMWARE_NAMES[source]
            try:
                release = await async_latest_release(self.hass, source)
            except ReleaseError as err:
                _LOGGER.debug("%s", err)
                release = None
            if release is not None:
                based = f" based on InfiniTime {release.base}" if release.base else ""
                label = f"{label} ({release.version}{based})"
            options.append(SelectOptionDict(value=source, label=label))
        return options

    async def async_step_firmware(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """What the watch runs, where the Firmware entity gets its updates,
        and a file to install now (optional; the test settings go with it)."""
        # The saved choice; before one is saved, what's on the watch.
        source = self.config_entry.options.get(
            CONF_FIRMWARE, FIRMWARE_HA if self._ha_control else FIRMWARE_STOCK
        )
        errors: dict[str, str] = {}
        reason = ""
        loaded = self.config_entry.state is ConfigEntryState.LOADED
        receipt_every, interval = (
            self.config_entry.runtime_data.transfer_settings if loaded else (None, INSTALL_INTERVAL)
        )
        if user_input is not None:
            source = user_input[CONF_FIRMWARE]
            if not user_input.get(CONF_FILE):
                return await self._save(**{CONF_FIRMWARE: source})
            window = user_input.get(CONF_RECEIPT_EVERY)
            receipt_every = int(window) if window is not None else None
            interval = int(user_input.get(CONF_INTERVAL, interval))
            if not loaded:
                return self.async_abort(reason="not_loaded")
            coordinator = self.config_entry.runtime_data
            if coordinator.installing:
                errors["base"] = "installing"
            else:
                try:
                    data = await self.hass.async_add_executor_job(
                        _read_upload, self.hass, user_input[CONF_FILE]
                    )
                    package = parse_package(data)
                except InvalidPackage as err:
                    errors[CONF_FILE] = "invalid_firmware"
                    reason = str(err)
                else:
                    coordinator.transfer_settings = (receipt_every, interval)
                    self._package_name = package.name
                    self._firmware_after = source
                    self._install = coordinator.async_start_firmware_install(
                        package, receipt_every=receipt_every, interval=interval
                    )
                    return await self.async_step_firmware_install()
        return self.async_show_form(
            step_id="firmware",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FIRMWARE, default=source): SelectSelector(
                        SelectSelectorConfig(
                            options=await self._firmware_options(),
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Optional(CONF_FILE): FileSelector(FileSelectorConfig(accept=".zip")),
                    vol.Optional(
                        CONF_RECEIPT_EVERY,
                        description=None if receipt_every is None else {"suggested_value": receipt_every},
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=RECEIPT_EVERY_MAX, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Required(CONF_INTERVAL, default=interval): NumberSelector(
                        NumberSelectorConfig(
                            min=INSTALL_INTERVAL_MIN,
                            max=INSTALL_INTERVAL_MAX,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            description_placeholders={"current": self._on_the_watch(), "reason": reason},
            errors=errors,
        )

    def _install_failure(self) -> str | None:
        """None if the install succeeded, else why it failed."""
        install = self._install
        assert install is not None and install.done()
        return "It was stopped." if install.cancelled() else install.result()

    async def async_step_firmware_install(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The install's progress, with a text for each stage (sending, a
        wait before another try), until it ends."""
        install = self._install
        assert install is not None
        coordinator = self.config_entry.runtime_data
        if self._waiter is None or (self._waiter.done() and not install.done()):
            self._stage = coordinator.install_stage
            self._waiter = self.hass.async_create_task(self._async_wait(install, self._stage))
        if not self._waiter.done():
            stage, attempt = self._stage or ("sending", 1)
            placeholders = {"name": self._package_name, "try": str(attempt), "tries": str(INSTALL_TRIES)}
            if stage == "waiting":
                action = "waiting"
            else:
                action = "installing" if attempt == 1 else "retrying"
            return self.async_show_progress(
                step_id="firmware_install",
                progress_action=action,
                description_placeholders=placeholders,
                progress_task=self._waiter,
            )
        return self.async_show_progress_done(
            next_step_id="firmware_failed" if self._install_failure() else "firmware_installed"
        )

    async def _async_wait(self, install: asyncio.Task[str | None], stage: tuple[str, int] | None) -> None:
        """Wait for the install to end or move to another stage, passing its
        percentage on to the dialog. Closing the dialog cancels this wait,
        and with it the install."""
        coordinator = self.config_entry.runtime_data
        moved = asyncio.Event()

        def update() -> None:
            if coordinator.firmware_progress is not None:
                self.async_update_progress(coordinator.firmware_progress / 100)
            if coordinator.install_stage != stage:
                moved.set()

        remove = coordinator.async_add_listener(update)
        stage_wait = asyncio.ensure_future(moved.wait())
        try:
            # never raises for the install's own result
            await asyncio.wait([install, stage_wait], return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if not install.done():
                coordinator.async_cancel_firmware_install()
            raise
        finally:
            stage_wait.cancel()
            remove()

    def _save_firmware_source(self) -> None:
        """The update source picked with the file, saved once the install ended."""
        options = self.config_entry.options
        if self._firmware_after is None or self._firmware_after == options.get(CONF_FIRMWARE, FIRMWARE_HA):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry, options={**options, CONF_FIRMWARE: self._firmware_after}
        )

    async def async_step_firmware_installed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._save_firmware_source()
        return self.async_abort(
            reason="firmware_installed", description_placeholders={"name": self._package_name}
        )

    async def async_step_firmware_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._save_firmware_source()
        return self.async_abort(
            reason="firmware_failed", description_placeholders={"reason": self._install_failure() or ""}
        )
