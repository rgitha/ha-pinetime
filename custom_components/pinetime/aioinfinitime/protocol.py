"""The HA Control GATT protocol, version 1: message encoding and decoding,
and the layout hash.

Every message fits in one 20-byte write or notification. Numbers are
little-endian; text is UTF-8, cut at a character boundary to fit.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum, IntFlag

PROTOCOL_VERSION = 1

SERVICE_UUID = "69350001-2ada-4b9c-9e0d-7389c2ddcbb2"
INFO_CHAR = "69350002-2ada-4b9c-9e0d-7389c2ddcbb2"
HOST_CHAR = "69350003-2ada-4b9c-9e0d-7389c2ddcbb2"
WATCH_CHAR = "69350004-2ada-4b9c-9e0d-7389c2ddcbb2"
STATUS_CHAR = "69350005-2ada-4b9c-9e0d-7389c2ddcbb2"

# Stock InfiniTime services read for the sensors and the firmware version.
FIRMWARE_REVISION_CHAR = "00002a26-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL_CHAR = "00002a19-0000-1000-8000-00805f9b34fb"
HEART_RATE_CHAR = "00002a37-0000-1000-8000-00805f9b34fb"
STEP_COUNT_CHAR = "00030001-78fc-48fe-8e23-433b3a1942d0"
# Stock InfiniTime services written to: the clock, notifications, weather and
# the alert that makes the watch vibrate.
CURRENT_TIME_CHAR = "00002a2b-0000-1000-8000-00805f9b34fb"
LOCAL_TIME_CHAR = "00002a0f-0000-1000-8000-00805f9b34fb"
NEW_ALERT_CHAR = "00002a46-0000-1000-8000-00805f9b34fb"
WEATHER_CHAR = "00050001-78fc-48fe-8e23-433b3a1942d0"
ALERT_LEVEL_CHAR = "00002a06-0000-1000-8000-00805f9b34fb"
# The watch keeps this many bytes of a notification (title, NUL, message).
MAX_NOTIFICATION_BYTES = 100

# Advertisement: manufacturer data under company ID 0xFFFF, starting 0x48.
MANUFACTURER_ID = 0xFFFF
ADVERT_MARKER = 0x48
ADVERT_LINK_WANTED = 0x01
# The watch's status or battery changed while Home Assistant wasn't linked:
# connect and read (firmware 1.16.0.8 and later). Cleared when Status is read.
ADVERT_STATUS_CHANGED = 0x02
# Bits 2-3: a status change number, counted up on each such change (firmware
# 1.16.0.9 and later), so each change makes a new advertisement.
ADVERT_STATUS_SEQUENCE_SHIFT = 2
ADVERT_STATUS_SEQUENCE_MASK = 0x03

MAX_PAGES = 8
TILES_PER_PAGE = 4
MAX_PAGE_NAME_BYTES = 18
MAX_TILE_NAME_BYTES = 24
MAX_TILE_AREA_BYTES = 16
# Host writes stay within 20 bytes (any ATT MTU): a Tile carries the first
# TILE_NAME_FIRST_BYTES of the name, a Tile name more the rest.
TILE_NAME_FIRST_BYTES = 15

VALUE_NONE = 0x7FFF
LEVEL_NONE = 255


class HostCode(IntEnum):
    LAYOUT_START = 0x01
    PAGE = 0x02
    TILE = 0x03
    TILE_RANGE = 0x04
    LAYOUT_END = 0x05
    TILE_NAME_MORE = 0x06
    TILE_AREA = 0x07
    STATE = 0x10
    COMMAND_RESULT = 0x11


class WatchCode(IntEnum):
    HELLO = 0x81
    LAYOUT_DONE = 0x82
    COMMAND = 0x83
    APP_STATE = 0x84
    STATUS = 0x85


class Domain(IntEnum):
    LIGHT = 1
    SWITCH = 2
    INPUT_BOOLEAN = 3
    FAN = 4
    COVER = 5
    CLIMATE = 6
    SCENE = 7
    SCRIPT = 8


DOMAINS: dict[str, Domain] = {
    "light": Domain.LIGHT,
    "switch": Domain.SWITCH,
    "input_boolean": Domain.INPUT_BOOLEAN,
    "fan": Domain.FAN,
    "cover": Domain.COVER,
    "climate": Domain.CLIMATE,
    "scene": Domain.SCENE,
    "script": Domain.SCRIPT,
}


class Features(IntFlag):
    NONE = 0
    BRIGHTNESS = 1 << 0
    COLOR_TEMP = 1 << 1
    COLOR = 1 << 2
    FAN_SPEED = 1 << 3
    COVER_POSITION = 1 << 4
    TARGET_TEMP = 1 << 5


class State(IntEnum):
    UNAVAILABLE = 0
    OFF = 1
    ON = 2
    OPEN = 3
    CLOSED = 4
    OPENING = 5
    CLOSING = 6
    HEAT = 7
    COOL = 8
    HEAT_COOL = 9
    AUTO = 10
    DRY = 11
    FAN_ONLY = 12


class Action(IntEnum):
    TOGGLE = 1
    TURN_ON = 2
    TURN_OFF = 3
    OPEN = 4
    CLOSE = 5
    STOP = 6
    RUN = 7
    SET_LEVEL = 8
    SET_COLOR_TEMP = 9
    SET_HUE = 10
    SET_TARGET_TEMP = 11


class Result(IntEnum):
    DONE = 0
    FAILED = 1
    UNAVAILABLE = 2


class Unit(IntEnum):
    NONE = 0
    CELSIUS = 1
    FAHRENHEIT = 2


def fit_text(text: str, max_bytes: int) -> bytes:
    """``text`` as UTF-8, cut at a character boundary to at most ``max_bytes``."""
    data = text.encode()
    if len(data) <= max_bytes:
        return data
    return data[:max_bytes].decode(errors="ignore").encode()


def _i16(value: int) -> int:
    return max(-32768, min(32767, value))


# ------------------------------------------------------------------ layout
@dataclass(frozen=True)
class TileRange:
    minimum: int
    maximum: int
    step: int
    unit: Unit = Unit.NONE


@dataclass(frozen=True)
class TileLayout:
    domain: Domain
    features: Features
    name: str
    range: TileRange | None = None
    area: str = ""  # shown on the button when its page shows areas


@dataclass(frozen=True)
class PageLayout:
    name: str
    tiles: tuple[TileLayout, ...]


@dataclass(frozen=True)
class Layout:
    """The pages as the watch gets them (none clears the watch's pages; the
    watch opens on the first). ``layout_id`` is a hash of everything sent,
    never 0 (the watch's "no layout")."""

    pages: tuple[PageLayout, ...]
    layout_id: int = field(init=False)

    def __post_init__(self) -> None:
        body = b"".join(self._body_messages())
        object.__setattr__(self, "layout_id", zlib.crc32(body) or 1)

    def _body_messages(self) -> list[bytes]:
        messages = [bytes([len(self.pages)])]
        for page_index, page in enumerate(self.pages):
            messages.append(encode_page(page_index, page.name))
            for tile_index, tile in enumerate(page.tiles):
                messages.extend(encode_tile(page_index, tile_index, tile))
                if tile.range is not None:
                    messages.append(encode_tile_range(page_index, tile_index, tile.range))
        return messages

    def messages(self) -> list[bytes]:
        """Layout start, a Page per page, a Tile per tile (with a Tile name
        more and a Tile area where needed), a Tile range where needed, then
        Layout end."""
        start = struct.pack("<BIB", HostCode.LAYOUT_START, self.layout_id, len(self.pages))
        end = struct.pack("<BI", HostCode.LAYOUT_END, self.layout_id)
        return [start, *self._body_messages()[1:], end]


def encode_page(page: int, name: str) -> bytes:
    return bytes([HostCode.PAGE, page]) + fit_text(name, MAX_PAGE_NAME_BYTES)


def encode_tile(page: int, tile: int, layout: TileLayout) -> list[bytes]:
    """A Tile with the name's first bytes, a Tile name more with the rest
    of the name when longer, and a Tile area when the tile shows its area."""
    name = fit_text(layout.name, MAX_TILE_NAME_BYTES)
    first = fit_text(name.decode(), TILE_NAME_FIRST_BYTES)
    messages = [bytes([HostCode.TILE, page, tile, layout.domain, int(layout.features)]) + first]
    if len(name) > len(first):
        messages.append(bytes([HostCode.TILE_NAME_MORE, page, tile]) + name[len(first) :])
    area = fit_text(layout.area, MAX_TILE_AREA_BYTES)
    if area:
        messages.append(bytes([HostCode.TILE_AREA, page, tile]) + area)
    return messages


def encode_tile_range(page: int, tile: int, tile_range: TileRange) -> bytes:
    return struct.pack(
        "<BBBhhHB",
        HostCode.TILE_RANGE,
        page,
        tile,
        _i16(tile_range.minimum),
        _i16(tile_range.maximum),
        max(0, min(0xFFFF, tile_range.step)),
        tile_range.unit,
    )


# ------------------------------------------------------------------ states
@dataclass(frozen=True)
class TileState:
    state: State = State.UNAVAILABLE
    level: int = LEVEL_NONE
    value_a: int = VALUE_NONE
    value_b: int = VALUE_NONE


def encode_state(page: int, tile: int, state: TileState) -> bytes:
    level = state.level if 0 <= state.level <= 100 else LEVEL_NONE
    return struct.pack(
        "<BBBBBhh",
        HostCode.STATE,
        page,
        tile,
        state.state,
        level,
        _i16(state.value_a),
        _i16(state.value_b),
    )


def encode_command_result(sequence: int, result: Result) -> bytes:
    return bytes([HostCode.COMMAND_RESULT, sequence & 0xFF, result])


# ---------------------------------------------------------- watch messages
@dataclass(frozen=True)
class Info:
    version: int
    max_pages: int
    tiles_per_page: int
    max_tile_name_bytes: int
    layout_id: int
    features: int = 0  # FEATURE_* bits; 0 from a watch that sends 8 bytes
    mtu: int | None = None  # the link's agreed ATT MTU, as the watch has it


# Info byte 8: the watch's DFU service takes image packets of up to the
# link's ATT MTU minus 3 bytes (not only 20).
FEATURE_LARGE_DFU_PACKETS = 0x01
# Info byte 8: the Status characteristic and Status notifications.
FEATURE_STATUS = 0x02

STATUS_CHARGING = 0x01
STATUS_POWER_PRESENT = 0x02
STATUS_VALIDATED = 0x04
STATUS_ALARM_RINGING = 0x08
STATUS_ALARM_SET = 0x10
# The watch holds no current weather (firmware 1.16.0.15 and later).
STATUS_NO_WEATHER = 0x20
NO_ALARM = 0xFFFFFFFF
# Status byte 1: the watch's notification setting.
NOTIFICATION_MODES = ("on", "off", "sleep")


@dataclass(frozen=True)
class Status:
    """Power, firmware validation, the notification setting and alarms."""

    charging: bool
    power_present: bool
    validated: bool
    alarm_ringing: bool
    notification_mode: str | None  # one of NOTIFICATION_MODES
    battery_mv: int | None
    seconds_to_alarm: int | None  # None: no alarm set
    no_weather: bool = False  # the watch wants the weather sent


def decode_status(data: bytes) -> Status | None:
    """Status: flags, notification mode, battery mV (uint16), seconds to the
    next alarm (uint32, NO_ALARM when none is set)."""
    if len(data) < 8:
        return None
    flags, mode, millivolts, seconds = struct.unpack_from("<BBHI", data)
    return Status(
        charging=bool(flags & STATUS_CHARGING),
        power_present=bool(flags & STATUS_POWER_PRESENT),
        validated=bool(flags & STATUS_VALIDATED),
        alarm_ringing=bool(flags & STATUS_ALARM_RINGING),
        notification_mode=NOTIFICATION_MODES[mode] if mode < len(NOTIFICATION_MODES) else None,
        battery_mv=millivolts or None,
        seconds_to_alarm=None if seconds == NO_ALARM or not flags & STATUS_ALARM_SET else seconds,
        no_weather=bool(flags & STATUS_NO_WEATHER),
    )


def decode_info(data: bytes) -> Info | None:
    """Info: 8 bytes, then (newer firmware) a features byte and the link's
    ATT MTU (uint16)."""
    if len(data) < 8:
        return None
    version, pages, tiles, name_bytes, layout_id = struct.unpack_from("<BBBBI", data)
    features = data[8] if len(data) >= 9 else 0
    mtu = struct.unpack_from("<H", data, 9)[0] if len(data) >= 11 else None
    return Info(version, pages, tiles, name_bytes, layout_id, features, mtu)


@dataclass(frozen=True)
class Hello:
    version: int
    layout_id: int
    app_open: bool


@dataclass(frozen=True)
class LayoutDone:
    layout_id: int
    complete: bool


@dataclass(frozen=True)
class Command:
    sequence: int
    page: int
    tile: int
    action: int  # an Action, or an unknown code
    value: int


@dataclass(frozen=True)
class AppState:
    app_open: bool
    page_shown: int


WatchMessage = Hello | LayoutDone | Command | AppState | Status


def decode_watch(data: bytes) -> WatchMessage | None:
    """A Watch notification, or None for anything not understood."""
    if not data:
        return None
    code, body = data[0], data[1:]
    if code == WatchCode.HELLO and len(body) >= 6:
        version, layout_id, flags = struct.unpack_from("<BIB", body)
        return Hello(version, layout_id, bool(flags & 0x01))
    if code == WatchCode.LAYOUT_DONE and len(body) >= 5:
        layout_id, result = struct.unpack_from("<IB", body)
        return LayoutDone(layout_id, result == 0)
    if code == WatchCode.COMMAND and len(body) >= 6:
        sequence, page, tile, action, value = struct.unpack_from("<BBBBh", body)
        return Command(sequence, page, tile, action, value)
    if code == WatchCode.STATUS:
        return decode_status(body)
    if code == WatchCode.APP_STATE and len(body) >= 2:
        return AppState(bool(body[0] & 0x01), body[1])
    return None


def decode_advert(manufacturer_data: dict[int, bytes]) -> int | None:
    """The flags byte from the watch's manufacturer data, or None if it isn't
    an HA Control watch's."""
    data = manufacturer_data.get(MANUFACTURER_ID)
    if not data or len(data) < 2 or data[0] != ADVERT_MARKER:
        return None
    return data[1]


def advert_status_sequence(flags: int) -> int:
    return (flags >> ADVERT_STATUS_SEQUENCE_SHIFT) & ADVERT_STATUS_SEQUENCE_MASK


def advert_version(flags: int) -> int:
    return flags >> 4


def decode_heart_rate(data: bytes) -> int | None:
    """Heart Rate Measurement: flags, then bpm (8 or 16 bits). 0 means not
    measured."""
    if len(data) < 2:
        return None
    if data[0] & 0x01:
        if len(data) < 3:
            return None
        bpm = data[1] | (data[2] << 8)
    else:
        bpm = data[1]
    return bpm or None


# --- Stock InfiniTime services


def encode_current_time(now: datetime) -> bytes:
    """Current Time: the watch's local date and time (it keeps local time)."""
    return struct.pack(
        "<HBBBBBBBB", now.year, now.month, now.day, now.hour, now.minute, now.second,
        now.isoweekday(), 0, 0,
    )


def decode_current_time(data: bytes) -> datetime | None:
    if len(data) < 7:
        return None
    year, month, day, hour, minute, second = struct.unpack_from("<HBBBBB", data)
    try:
        return datetime(year, month, day, hour, minute, second)  # noqa: DTZ001 - the watch keeps local time
    except ValueError:
        return None


def encode_local_time(utc_offset_seconds: int, dst_seconds: int) -> bytes:
    """Local Time Information: the standard offset and the daylight saving
    offset, each in 15-minute steps."""
    return struct.pack("<bb", round((utc_offset_seconds - dst_seconds) / 900), round(dst_seconds / 900))


def encode_notification(title: str, message: str) -> bytes:
    """New Alert (simple alert, one new): the title, a NUL and the message,
    cut to what the watch keeps."""
    text = title.encode()[:MAX_NOTIFICATION_BYTES] + b"\0" + message.encode()
    text = text[:MAX_NOTIFICATION_BYTES - 1]
    text = text.decode(errors="ignore").encode()  # don't cut a character in half
    return bytes([0x00, 0x01, 0x00]) + text


class WeatherIcon(IntEnum):
    SUN = 0
    CLOUDS_SUN = 1
    CLOUDS = 2
    BROKEN_CLOUDS = 3
    SHOWERS = 4
    RAIN = 5
    THUNDERSTORM = 6
    SNOW = 7
    MIST = 8
    UNKNOWN = 255


# Home Assistant weather conditions to the watch's icons.
WEATHER_ICONS: dict[str, WeatherIcon] = {
    "sunny": WeatherIcon.SUN,
    "clear-night": WeatherIcon.SUN,
    "partlycloudy": WeatherIcon.CLOUDS_SUN,
    "cloudy": WeatherIcon.BROKEN_CLOUDS,
    "fog": WeatherIcon.MIST,
    "hail": WeatherIcon.SNOW,
    "lightning": WeatherIcon.THUNDERSTORM,
    "lightning-rainy": WeatherIcon.THUNDERSTORM,
    "pouring": WeatherIcon.SHOWERS,
    "rainy": WeatherIcon.RAIN,
    "snowy": WeatherIcon.SNOW,
    "snowy-rainy": WeatherIcon.SNOW,
    "windy": WeatherIcon.CLOUDS,
    "windy-variant": WeatherIcon.CLOUDS,
    "exceptional": WeatherIcon.UNKNOWN,
}


def _hundredths(celsius: float | None) -> int:
    if celsius is None:
        return 0
    return max(-32768, min(32767, round(celsius * 100)))


def encode_current_weather(
    timestamp: int,
    temperature: float | None,
    low: float | None,
    high: float | None,
    location: str,
    condition: str | None,
) -> bytes:
    """Current weather, message version 1: the time (seconds, the watch's
    local time), temperatures in hundredths of a degree Celsius, the place
    (32 bytes), the icon, and sunrise and sunset left unknown."""
    place = location.encode()[:32].decode(errors="ignore").encode().ljust(32, b"\0")
    icon = WEATHER_ICONS.get(condition or "", WeatherIcon.UNKNOWN)
    return (
        struct.pack("<BBQhhh", 0, 1, timestamp, _hundredths(temperature), _hundredths(low), _hundredths(high))
        + place
        + struct.pack("<Bhh", icon, -1, -1)
    )


def encode_forecast(timestamp: int, days: list[tuple[float | None, float | None, str | None]]) -> bytes:
    """Forecast, message version 0: up to 5 days of low, high and icon."""
    days = days[:5]
    out = struct.pack("<BBQB", 1, 0, timestamp, len(days))
    for low, high, condition in days:
        out += struct.pack(
            "<hhB", _hundredths(low), _hundredths(high), WEATHER_ICONS.get(condition or "", WeatherIcon.UNKNOWN)
        )
    return out
