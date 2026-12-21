"""Constants for the PineTime integration."""
from __future__ import annotations

DOMAIN = "pinetime"

CONF_PERSISTENT = "persistent"
CONF_PAGES = "pages"
CONF_PAGE_NAME = "name"
CONF_PAGE_ENTITIES = "entities"
CONF_PAGE_AREAS = "show_areas"

# The event fired for each command from the watch.
EVENT_COMMAND = f"{DOMAIN}_command"
# Fired just before each service call a watch button makes, in the same
# context, so Home Assistant's activity shows the watch as what did it.
EVENT_WATCH_ACTION = f"{DOMAIN}_watch_action"

# Entity domains a tile can show.
TILE_DOMAINS = ["light", "switch", "input_boolean", "fan", "cover", "climate", "scene", "script"]

# Read the watch when the last read is older than this (seconds).
STALE_AFTER = 60.0
# How often to check whether a read is due (seconds).
CHECK_INTERVAL = 10
# After background reads fail in a row, wait this long before the next one
# (seconds): the first failure, the second, then every later one. Any
# successful exchange with the watch resets it.
FAILED_READ_BACKOFF = (120.0, 180.0, 300.0)
# A status change whose read failed is read again after this many seconds
# times the failures in a row, up to STATUS_RETRY_MAX.
STATUS_RETRY = 10.0
STATUS_RETRY_MAX = 60.0
# A failed connection attempt counts towards the "can't connect" warning only
# if the watch advertised within this many seconds.
HEARD_RECENTLY = 30
# A command's service call must finish within this (seconds), so its result
# reaches the watch before the tile shows it failed (5 s from the tap).
SERVICE_TIMEOUT = 4.0

# Entry data: the last link found HA Control (False: stock InfiniTime). The
# entities follow it; a link that finds otherwise reloads the entry.
CONF_HA_CONTROL = "ha_control"
# Options: the firmware offered, and the weather entity sent to the watch.
CONF_FIRMWARE = "firmware"
CONF_WEATHER_ENTITY = "weather_entity"
FIRMWARE_HA = "infinitime_ha"
FIRMWARE_STOCK = "infinitime"

# Firmware releases: the latest release of each GitHub repository, and its
# InfiniTime DFU zip. InfiniTime HA's release notes name the InfiniTime
# version it is based on, in a line like "Based on InfiniTime 1.16.1+".
FIRMWARE_REPOS = {FIRMWARE_HA: "rgitha/InfiniTime", FIRMWARE_STOCK: "InfiniTimeOrg/InfiniTime"}
FIRMWARE_NAMES = {FIRMWARE_HA: "InfiniTime HA", FIRMWARE_STOCK: "Stock InfiniTime"}
FIRMWARE_ASSET = r"pinetime-mcuboot-app-dfu-.*\.zip"

# Weather: sent again when it changes, and at least this often (seconds), as
# the watch drops weather older than a day and forgets it when it restarts.
WEATHER_RESEND = 3600
# How often to look for a new release (seconds): two look-ups each time, well
# inside GitHub's 60 an hour for clients without a login.
RELEASE_CHECK_INTERVAL = 3600
