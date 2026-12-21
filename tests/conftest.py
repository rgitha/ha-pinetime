"""Home Assistant test setup, and a fake watch that answers like HA Control."""
from __future__ import annotations

import asyncio
import struct
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pinetime.aioinfinitime import dfu, protocol
from custom_components.pinetime.aioinfinitime import watch as watchmod
from custom_components.pinetime.const import DOMAIN

ADDRESS = "C7:2A:00:00:00:01"
UNIQUE_ID = "c7:2a:00:00:00:01"
NAME = "InfiniTime"
HA_CONTROL_DATA = {protocol.MANUFACTURER_ID: bytes([protocol.ADVERT_MARKER, 0x10])}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def fast_dfu(monkeypatch):
    """A short wait for the watch's answers."""
    monkeypatch.setattr(dfu, "STEP_TIMEOUT", 0.2)
    monkeypatch.setattr(dfu._Transfer._response, "__defaults__", (0.2,))  # bound when defined


@pytest.fixture(autouse=True)
def releases():
    """The latest firmware release, as GitHub would answer (None: no
    release); never looked up over the network."""
    mock = AsyncMock(return_value=None)
    with patch("custom_components.pinetime.update.async_latest_release", mock), patch(
        "custom_components.pinetime.config_flow.async_latest_release", mock
    ):
        yield mock


@pytest.fixture(autouse=True)
def no_deps():
    # Skip setting up the bluetooth_adapters dependency in the test hass.
    with patch("homeassistant.setup.async_process_deps_reqs", AsyncMock()), patch(
        "homeassistant.config_entries.async_process_deps_reqs", AsyncMock(), create=True
    ):
        yield


class FakeWatch:
    """Stands in for BleakClient connected to a PineTime with HA Control:
    answers Info, sends Hello on subscribe (then any queued commands), takes
    the layout and answers Layout done, keeps the States and Command results
    it is sent."""

    def __init__(self) -> None:
        self.is_connected = False
        self.has_service = True
        self.version = protocol.PROTOCOL_VERSION
        self.layout_id = 0  # held in flash
        self.app_open = False
        self.answers_hello = True
        self.fail_connect = False
        self.connects = 0
        self.notify = None
        self.on_disconnect = None
        self.writes: list[bytes] = []
        self.states: dict[tuple[int, int], bytes] = {}
        self.results: list[tuple[int, int]] = []
        self.queued: list[bytes] = []  # commands sent straight after Hello
        self.pages: list[str] = []
        self._incoming: dict = {}
        self.battery = 80
        self.heart_rate = 0
        self.steps = 1234
        self.firmware = "1.16.0"
        self.dfu = FakeDfu(self)
        self.conn_params: list[tuple[int, int, int, int]] = []
        self.large_dfu: bool | None = None  # None: an older firmware's 8-byte Info
        self.watch_mtu = 256
        self.mtu_size = 256  # Home Assistant's client
        self.refuse_params = False
        # Status (firmware 1.16.0.6 and later): flags, notification mode, mV, seconds to the alarm
        self.has_status = False
        self.status = struct.pack("<BBHI", protocol.STATUS_VALIDATED, 0, 3900, protocol.NO_ALARM)
        # HA's saved services predate Status (until the saved list is cleared)
        self.stale_services = False
        self.cache_clears = 0
        # the clock (local, as the watch keeps it) and the time zone (15-minute steps)
        self.clock: datetime | None = None  # None: a clock in sync with the test's
        self.zone = bytes([0, 0])
        self.time_writes: list[bytes] = []
        self.zone_writes: list[bytes] = []
        self.alerts: list[bytes] = []
        self.alert_levels: list[bytes] = []
        self.weather: list[bytes] = []
        self.services = SimpleNamespace(
            get_service=lambda uuid: object()
            if uuid == protocol.SERVICE_UUID and self.has_service
            else None
        )

    # --- what the watch sends
    def _send(self, data: bytes) -> None:
        if self.notify is not None:
            asyncio.get_running_loop().call_soon(self.notify, None, bytearray(data))

    def hello(self) -> bytes:
        return struct.pack("<BBIB", protocol.WatchCode.HELLO, self.version, self.layout_id,
                           1 if self.app_open else 0)

    def command(self, sequence: int, page: int, tile: int, action: int, value: int = 0) -> bytes:
        return struct.pack("<BBBBBh", protocol.WatchCode.COMMAND, sequence, page, tile, action, value)

    def tap(self, *args) -> None:
        """A tap while the link is up."""
        self._send(self.command(*args))

    # --- BleakClient (Home Assistant's wrapper)
    async def set_connection_params(self, min_interval, max_interval, latency, timeout) -> None:
        if self.refuse_params:
            raise watchmod.BleakError("Bluetooth connection params error: 0x16")
        self.conn_params.append((min_interval, max_interval, latency, timeout))

    async def clear_cache(self) -> bool:
        self.cache_clears += 1
        self.stale_services = False
        return True

    async def disconnect(self) -> None:
        was = self.is_connected
        self.is_connected = False
        self.notify = None
        if was and self.on_disconnect:
            self.on_disconnect(self)

    async def read_gatt_char(self, uuid):
        if uuid == protocol.INFO_CHAR:
            info = struct.pack("<BBBBI", self.version, 8, 4, 15, self.layout_id)
            if self.large_dfu is not None or self.has_status:  # firmware 1.16.0.4 and later
                features = (protocol.FEATURE_LARGE_DFU_PACKETS if self.large_dfu else 0) | (
                    protocol.FEATURE_STATUS if self.has_status else 0
                )
                info += struct.pack("<BH", features, self.watch_mtu)
            return info
        if uuid == protocol.STATUS_CHAR:
            assert self.has_status and self.has_service
            if self.stale_services:
                raise watchmod.BleakCharacteristicNotFoundError(uuid)
            return self.status
        if uuid == protocol.CURRENT_TIME_CHAR:
            clock = self.clock or dt_util.now().replace(tzinfo=None, microsecond=0)
            return protocol.encode_current_time(clock)
        if uuid == protocol.LOCAL_TIME_CHAR:
            return self.zone
        if uuid == protocol.BATTERY_LEVEL_CHAR:
            return bytes([self.battery])
        if uuid == protocol.HEART_RATE_CHAR:
            return bytes([0, self.heart_rate])
        if uuid == protocol.STEP_COUNT_CHAR:
            return struct.pack("<I", self.steps)
        if uuid == protocol.FIRMWARE_REVISION_CHAR:
            return self.firmware.encode()
        raise AssertionError(f"unexpected read {uuid}")

    async def start_notify(self, uuid, callback) -> None:
        if uuid == dfu.CONTROL_POINT_CHAR:
            self.dfu.notify = callback
            return
        assert uuid == protocol.WATCH_CHAR
        self.notify = callback
        if self.answers_hello:
            self._send(self.hello())
            for command in self.queued:
                self._send(command)
            self.queued = []

    async def stop_notify(self, uuid) -> None:
        assert uuid == dfu.CONTROL_POINT_CHAR
        self.dfu.unsubscribed += 1
        self.dfu.notify = None

    async def write_gatt_char(self, uuid, data, response=True) -> None:
        if uuid in (dfu.CONTROL_POINT_CHAR, dfu.PACKET_CHAR):
            await self.dfu.write(uuid, bytes(data), response)
            return
        if uuid == protocol.CURRENT_TIME_CHAR:
            self.time_writes.append(bytes(data))
            self.clock = protocol.decode_current_time(bytes(data))
            return
        if uuid == protocol.LOCAL_TIME_CHAR:
            self.zone_writes.append(bytes(data))
            self.zone = bytes(data)
            return
        if uuid == protocol.NEW_ALERT_CHAR:
            self.alerts.append(bytes(data))
            return
        if uuid == protocol.ALERT_LEVEL_CHAR:
            assert not response
            self.alert_levels.append(bytes(data))
            return
        if uuid == protocol.WEATHER_CHAR:
            self.weather.append(bytes(data))
            return
        assert uuid == protocol.HOST_CHAR and response and self.has_service
        data = bytes(data)
        assert len(data) <= 20, "every message fits one 20-byte write"
        self.writes.append(data)
        code = data[0]
        if code == protocol.HostCode.LAYOUT_START:
            assert len(data) == 6
            layout_id, count = struct.unpack_from("<IB", data, 1)
            self._incoming = {"id": layout_id, "count": count, "pages": {}}
            self.states.clear()
        elif code == protocol.HostCode.PAGE:
            self._incoming["pages"][data[1]] = data[2:].decode()
        elif code == protocol.HostCode.LAYOUT_END:
            (layout_id,) = struct.unpack_from("<I", data, 1)
            incoming = self._incoming
            complete = layout_id == incoming.get("id") and len(incoming["pages"]) == incoming["count"]
            if complete:
                self.layout_id = layout_id
                self.pages = [incoming["pages"][i] for i in range(incoming["count"])]
            self._send(struct.pack("<BIB", protocol.WatchCode.LAYOUT_DONE, layout_id, 0 if complete else 1))
        elif code == protocol.HostCode.STATE:
            self.states[(data[1], data[2])] = data
        elif code == protocol.HostCode.COMMAND_RESULT:
            self.results.append((data[1], data[2]))


class FakeDfu:
    """InfiniTime's DFU service, as DfuService.cpp runs it: the state
    machine, receipts every n packets, the CRC check, and a restart (the link
    drops) on Activate. ``disabled``: Settings > Over-the-air is off."""

    def __init__(self, watch: FakeWatch) -> None:
        self.watch = watch
        self.notify = None
        self.disabled = False
        self.state = "idle"
        self.size = 0
        self.crc = 0
        self.every = 0
        self.packets = 0
        self.image = bytearray()
        self.lose_packet_at: int | None = None  # this image packet never arrives (count from 1)
        self.lose_times: int | None = None  # in that many transfers only (None: every one)
        self.receipt_windows: list[int] = []  # the window each transfer asked for
        self.installed: bytes | None = None  # the image, once activated
        self.receipt_delay = 0.0  # seconds before each receipt goes out
        self.packet_sizes: set[int] = set()  # image packet sizes seen
        self.repeat_receipt_at: int | None = None  # this receipt (count from 1) arrives twice
        self.receipts = 0
        self.unsubscribed = 0  # stop_notify calls on the control point

    def reset(self) -> None:
        """What the watch's 10 s timer does to an unfinished transfer."""
        self.state = "idle"
        self.size = self.crc = self.every = self.packets = 0
        self.sent_packets = 0
        self.image = bytearray()

    def _send(self, *data: int | bytes, delay: float = 0.0) -> None:
        payload = b"".join(bytes([d]) if isinstance(d, int) else d for d in data)
        notify = self.notify
        asyncio.get_running_loop().call_later(delay, lambda: notify(None, bytearray(payload)))

    async def write(self, uuid, data: bytes, response: bool) -> None:
        if self.disabled:
            raise watchmod.BleakError("ATT error: Insufficient Authorization")
        if uuid == dfu.PACKET_CHAR:
            limit = min(self.watch.watch_mtu, self.watch.mtu_size) - 3 if self.watch.large_dfu else 20
            assert not response and len(data) <= limit, f"{len(data)} bytes, the watch takes {limit}"
            self.packet_sizes.add(len(data)) if self.state == "data" else None
            self._packet(data)
            return
        assert response or data == b"\x05"
        op = data[0]
        if op == 0x01:
            assert data[1] == 0x04
            self.reset()  # an unfinished transfer is dropped by the time a new one starts
            self.state = "start"
        elif op == 0x02 and data[1] == 0x00:
            assert self.state == "init"
        elif op == 0x02 and data[1] == 0x01:
            self._send(0x10, 0x02, 0x01)
        elif op == 0x08:
            self.every = data[1]
            self.receipt_windows.append(data[1])
        elif op == 0x03:
            self.state = "data"
        elif op == 0x04:
            self.state = "validate"
            ok = len(self.image) == self.size and dfu.crc16(bytes(self.image)) == self.crc
            self._send(0x10, 0x04, 0x01 if ok else 0x05)
            if ok:
                self.state = "validated"
        elif op == 0x05 and self.state == "validated":
            self.installed = bytes(self.image)
            self.watch.firmware = "1.16.1"
            asyncio.get_running_loop().call_soon(
                lambda: asyncio.ensure_future(self.watch.disconnect())
            )

    def _packet(self, data: bytes) -> None:
        if self.state == "start":
            self.size = int.from_bytes(data[8:12], "little")
            self.state = "init"
            self._send(0x10, 0x01, 0x01)
        elif self.state == "init":
            count = int.from_bytes(data[8:10], "little")
            self.crc = int.from_bytes(data[10 + 2 * count : 12 + 2 * count], "little")
        elif self.state == "data":
            self.sent_packets = getattr(self, "sent_packets", 0) + 1
            if self.sent_packets == self.lose_packet_at:
                if self.lose_times is not None:
                    self.lose_times -= 1
                    if self.lose_times == 0:
                        self.lose_packet_at = None
                return  # dropped on the way (a proxy's full buffer): the watch never sees it
            self.packets += 1
            self.image += data
            if len(self.image) >= self.size:
                self._send(0x10, 0x03, 0x01)
            elif self.every and self.packets % self.every == 0:
                self._send(0x11, len(self.image).to_bytes(4, "little"), delay=self.receipt_delay)
                self.receipts += 1
                if self.receipts == self.repeat_receipt_at:  # delivered twice on the way
                    self._send(0x11, len(self.image).to_bytes(4, "little"), delay=self.receipt_delay)


def dfu_zip(image: bytes, *, crc: int | None = None, extra: dict | None = None) -> bytes:
    """An InfiniTime DFU zip for ``image``."""
    import io
    import json
    import zipfile

    init = struct.pack("<HHIHHH", 0x52, 0xFFFF, 0xFFFFFFFF, 1, 0xFFFE,
                       dfu.crc16(image) if crc is None else crc)
    manifest = {"manifest": {"application": {"bin_file": "app.bin", "dat_file": "app.dat"},
                             "dfu_version": 0.5, **(extra or {})}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("app.bin", image)
        archive.writestr("app.dat", init)
    return buf.getvalue()


@pytest.fixture
def client(monkeypatch) -> FakeWatch:
    fake = FakeWatch()

    async def _connect(_dev, on_disconnect):
        fake.connects += 1
        if fake.fail_connect:
            raise watchmod.BleakError("out of range")
        fake.on_disconnect = on_disconnect
        fake.is_connected = True
        return fake

    monkeypatch.setattr(watchmod, "_raw_connect", _connect)
    monkeypatch.setattr(watchmod, "RECONNECT_GAP", 0.0)
    monkeypatch.setattr(watchmod, "_LINK_DOWN_AT", {})
    return fake


def service_info(address: str = ADDRESS, name: str = NAME, manufacturer_data=None, rssi: int = -60):
    return SimpleNamespace(
        address=address,
        name=name,
        rssi=rssi,
        source="local",
        time=time.monotonic(),
        manufacturer_data=HA_CONTROL_DATA if manufacturer_data is None else manufacturer_data,
        service_uuids=[],
        service_data={},
        connectable=True,
        device=SimpleNamespace(address=address, name=name, details=None),
    )


def make_entry(hass, options=None, *, persistent: bool = False) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PineTime",
        unique_id=UNIQUE_ID,
        data={"address": ADDRESS},
        options=options if options is not None else {"persistent": persistent, "pages": []},
    )
    entry.add_to_hass(hass)
    return entry


BT = "homeassistant.components.bluetooth"
BT_COORD = f"{BT}.update_coordinator"


@pytest.fixture
def adverts():
    """The coordinator's advertisement callbacks, per setup."""
    return []


@pytest.fixture
def bluetooth(adverts):
    info = service_info()
    patches = [
        patch(f"{BT}.async_ble_device_from_address", return_value=info.device),
        patch(f"{BT}.async_last_service_info", return_value=info),
        patch(f"{BT}.async_discovered_service_info", return_value=[info]),
        patch(f"{BT}.async_rediscover_address"),
        patch(f"{BT}.async_scanner_by_source", return_value=SimpleNamespace(name="esp32-proxy")),
        patch(f"{BT_COORD}.async_address_present", return_value=True),
        patch(
            f"{BT_COORD}.async_register_callback",
            side_effect=lambda hass, cb, matcher, mode, **_: adverts.append(cb) or (lambda: None),
        ),
        patch(f"{BT_COORD}.async_track_unavailable", return_value=lambda: None),
    ]
    for p in patches:
        p.start()
    yield info
    for p in patches:
        p.stop()


PAGES = [
    {"name": "Home", "entities": ["input_boolean.lamp", "input_boolean.fan"]},
    {"name": "Night", "entities": ["input_boolean.heater"]},
]


@pytest.fixture
async def booleans(hass: HomeAssistant):
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"lamp": {}, "fan": {}, "heater": {}}}
    )
    yield
    for entry in hass.config_entries.async_entries("pinetime"):
        if entry.state.recoverable or entry.state.value == "loaded":
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def settle(hass):
    """Let the background work (links, pushes, commands) finish."""
    for _ in range(3):
        await hass.async_block_till_done(wait_background_tasks=True)


async def setup(hass, adverts, *, persistent=False, pages=PAGES):
    entry = make_entry(hass, {"persistent": persistent, "pages": pages})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    return entry
