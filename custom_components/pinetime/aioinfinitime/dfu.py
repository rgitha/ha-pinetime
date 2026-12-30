"""Firmware install over InfiniTime's DFU service (legacy Nordic DFU).

A firmware package is InfiniTime's DFU zip
(``pinetime-mcuboot-app-dfu-<version>.zip``): ``manifest.json`` names the
application's image (.bin) and init packet (.dat). The transfer follows
InfiniTime's doc/ble.md, "Firmware Upgrades":

1. Control point ``01 04``: start, application image.
2. Packet: the sizes (soft device 0, bootloader 0, application), little
   endian. The watch erases its spare slot, then answers ``10 01 01``.
3. Control point ``02 00``, packet: the init packet, control point ``02 01``;
   the watch answers ``10 02 01``.
4. Control point ``08 n``: a receipt every n packets; ``03``: the image
   follows.
5. Packet: the image in writes without response, 20 bytes each (or up to
   253 to a watch with HA Control's large-packets feature). After every n
   packets the watch answers ``11`` and the bytes it has, which must match
   the bytes sent before the next n go out (a receipt that repeats the last
   count, delivered twice on the way, is skipped); at the end it answers
   ``10 03 01``.
6. Control point ``04``: validate (the image's CRC against the init
   packet's); the watch answers ``10 04 01``.
7. The subscription to the replies ends (also when a transfer fails, so a
   Bluetooth proxy keeps none behind). Control point ``05``, without
   response: the watch restarts into the new firmware. MCUBoot keeps the old one until the new one is validated in
   Settings > Firmware on the watch.

The watch drops the transfer after 10 s without a write, so every wait for
a receipt is shorter than that.

The packets are writes without response, which a Bluetooth proxy can drop
when its buffer is full; one dropped packet means the watch never reaches its
next receipt, and InfiniTime can't report how much it holds, so the transfer
can't resume. So no more than a few packets (the receipt window,
RECEIPT_EVERY unless an install sets another) wait for the watch's receipt at
a time. During the transfer the link asks for a short connection interval
(INSTALL_INTERVAL unless an install sets another, see watch.py). Each step is logged at debug (not
each receipt), and every error names the step it stopped at.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from bleak import BleakClient
from bleak.exc import BleakError

_LOGGER = logging.getLogger(__name__)

CONTROL_POINT_CHAR = "00001531-1212-efde-1523-785feabcd123"
PACKET_CHAR = "00001532-1212-efde-1523-785feabcd123"

CHUNK = 20  # bytes per packet write that every InfiniTime takes
MAX_PACKET = 253  # bytes: the most a watch with FEATURE_LARGE_DFU_PACKETS takes (ATT MTU 256 - 3)
# Packets between the watch's receipts: the most that wait at once. A
# Bluetooth proxy's share of its controller's buffers for one link (about 10
# with 3 links open) bounds it: a CHUNK-byte packet takes one buffer, a large
# packet two. Tested through a proxy: 10 small or 5 large work, one more fails.
RECEIPT_EVERY = 8
RECEIPT_EVERY_LARGE = 4  # the same for packets larger than CHUNK
RECEIPT_EVERY_MAX = 255  # the watch takes it as one byte
# Connection interval asked for during a transfer (units of 1.25 ms): 16.25 ms.
# An ESP32-S3 proxy's controller refuses short intervals while it holds other
# links (11 was refused), so 13.
# Not a factor of a proxy's usual hold intervals (53 in a multi-proxy's High
# capacity mode), so the proxy can schedule it. A refusal leaves the link's
# interval as it was.
INSTALL_INTERVAL = 13
INSTALL_INTERVAL_MIN = 6  # 7.5 ms, the Bluetooth minimum
INSTALL_INTERVAL_MAX = 400  # 500 ms: stays well inside the supervision timeout
INSTALL_LATENCY = 0
INSTALL_SUPERVISION_TIMEOUT = 400  # units of 10 ms: 4 s
MAX_IMAGE = 475136  # bytes: the watch's spare slot (DfuService.h maxSize)
MAX_MANIFEST = 16 * 1024  # bytes: InfiniTime's manifest.json is about 300
START_TIMEOUT = 30.0  # the watch erases its spare slot before answering
STEP_TIMEOUT = 8.0  # any other answer: under the watch's own 10 s
VALIDATE_TIMEOUT = 30.0  # the watch reads the whole image back for its CRC
WRITE_TIMEOUT = 5.0
UNSUBSCRIBE_TIMEOUT = 2.0  # the unsubscribe at the end of a transfer, best-effort
RESTART_WAIT = 10.0  # seconds to let the watch drop the link as it restarts
# The watch drops an unfinished transfer after 10 s without a write (a dropped
# link doesn't end it), and ignores a new Start until then.
RESET_WAIT = 11.0
# Tries of an install whose pieces get lost, each with a smaller receipt
# window (see window_for_try), before it fails.
INSTALL_TRIES = 3

_START = 0x01
_INIT = 0x02
_RECEIVE = 0x03
_VALIDATE = 0x04
_ACTIVATE = 0x05
_RECEIPT_REQUEST = 0x08
_RESPONSE = 0x10
_RECEIPT = 0x11
_APPLICATION = 0x04
_OK = 0x01

_STEPS = {
    _START: "Start",
    _INIT: "Init packet",
    _RECEIVE: "Image",
    _VALIDATE: "Validate",
    _ACTIVATE: "Activate",
    _RECEIPT_REQUEST: "Receipt interval",
}

_ERRORS = {
    0x02: "the watch was in the wrong state",
    0x03: "the watch doesn't support this",
    0x04: "the image is too big for the watch",
    0x05: "the image's CRC didn't match (the transfer was damaged)",
    0x06: "the watch couldn't complete the step",
}

Progress = Callable[[int, int], None]  # bytes sent, bytes in all
PacketSize = int | Callable[[], Awaitable[int]]


class InvalidPackage(Exception):
    """The file isn't an InfiniTime DFU package."""


class DfuError(Exception):
    """The transfer failed."""


class DfuDisabled(DfuError):
    """Firmware updates are turned off on the watch (Settings > Over-the-air)."""


class NoAnswer(DfuError):
    """The watch didn't answer in time."""


class PiecesLost(DfuError):
    """Image packets didn't all reach the watch (a proxy's full queue drops
    them): its receipt didn't come or counts fewer bytes. Worth another try
    with a smaller receipt window."""

    def __init__(self, message: str, window: int) -> None:
        super().__init__(message)
        self.window = window  # the receipt window this transfer used


def window_for_try(first: int, attempt: int) -> int:
    """The receipt window for try ``attempt`` (from 1) of an install whose
    first try used ``first``: each try steps down by 25% of the first window,
    rounded down and at least 1, never below 1 (4, 3, 2 and 8, 6, 4)."""
    step = max(1, first // 4)
    return max(1, first - step * (attempt - 1))


@dataclass(frozen=True)
class FirmwarePackage:
    image: bytes  # the .bin
    init_packet: bytes  # the .dat
    name: str  # the image's file name


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE, as the init packet carries it."""
    crc = 0xFFFF
    for byte in data:
        crc = ((crc >> 8) | (crc << 8)) & 0xFFFF
        crc ^= byte
        crc ^= (crc & 0xFF) >> 4
        crc ^= (crc << 12) & 0xFFFF
        crc ^= ((crc & 0xFF) << 5) & 0xFFFF
    return crc


def _read_entry(archive: zipfile.ZipFile, name: str, limit: int, what: str) -> bytes:
    """An entry of the zip, refused before it is unpacked when it says it is
    larger than ``limit``. zipfile gives back no more than the size an entry
    says it has, so an entry that lies about its size fails its CRC check."""
    size = archive.getinfo(name).file_size
    if size > limit:
        raise InvalidPackage(f"the {what} is {size} bytes (up to {limit})")
    return archive.read(name)


def parse_package(data: bytes) -> FirmwarePackage:
    """The image and init packet of a DFU zip, checked: an application
    image that fits the watch, with the CRC its init packet expects. Each
    entry's size is checked before it is unpacked. Blocking (it unpacks and
    checksums the image): run it in an executor."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = json.loads(_read_entry(archive, "manifest.json", MAX_MANIFEST, "manifest"))["manifest"]
            if set(manifest) - {"application", "dfu_version"}:
                raise InvalidPackage("it updates more than the application")
            application = manifest["application"]
            image = _read_entry(archive, application["bin_file"], MAX_IMAGE, "image")
            init_packet = _read_entry(archive, application["dat_file"], CHUNK, "init packet")
            name = str(application["bin_file"])
    except InvalidPackage:
        raise
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError) as err:
        raise InvalidPackage(f"it isn't an InfiniTime DFU zip ({err})") from err
    if not image:
        raise InvalidPackage("the image is empty")
    if len(init_packet) < 14:
        raise InvalidPackage(f"the init packet is {len(init_packet)} bytes")
    softdevices = int.from_bytes(init_packet[8:10], "little")
    end = 10 + 2 * softdevices
    if len(init_packet) < end + 2:
        raise InvalidPackage("the init packet is cut short")
    if int.from_bytes(init_packet[end : end + 2], "little") != crc16(image):
        raise InvalidPackage("the image doesn't match its init packet's CRC")
    return FirmwarePackage(image, init_packet, name)


def _write_error(what: str, err: BleakError) -> DfuError:
    """DfuDisabled for the watch's "insufficient authorization" (Settings >
    Over-the-air off), else DfuError."""
    if "authori" in str(err).lower():
        return DfuDisabled("firmware updates are turned off on the watch")
    return DfuError(f"{what} could not be sent: {err}")


class _Transfer:
    """One transfer on a connected BleakClient."""

    def __init__(
        self,
        client: BleakClient,
        package: FirmwarePackage,
        progress: Progress,
        receipt_every: int | None,
        packet_size: PacketSize,
    ) -> None:
        self._client = client
        self._receipt_every_set = receipt_every
        self._receipt_every = receipt_every or RECEIPT_EVERY
        self._packet_size_source = packet_size
        self._packet_size = CHUNK
        self._package = package
        self._progress = progress
        self._answers: asyncio.Queue[bytes] = asyncio.Queue()

    def _on_notify(self, _char: object, data: bytearray) -> None:
        self._answers.put_nowait(bytes(data))

    async def _control(self, payload: bytes, *, response: bool = True) -> None:
        step = _STEPS.get(payload[0], f"{payload[0]:#04x}")
        _LOGGER.debug("DFU >> control %s (%s)", payload.hex(), step)
        try:
            await asyncio.wait_for(
                self._client.write_gatt_char(CONTROL_POINT_CHAR, payload, response=response),
                WRITE_TIMEOUT,
            )
        except (TimeoutError, asyncio.TimeoutError) as err:
            raise DfuError(f"the watch didn't acknowledge the {step} step") from err
        except BleakError as err:
            raise _write_error(f"the {step} step", err) from err

    async def _packet(self, payload: bytes, what: str) -> None:
        try:
            await asyncio.wait_for(
                self._client.write_gatt_char(PACKET_CHAR, payload, response=False),
                WRITE_TIMEOUT,
            )
        except (TimeoutError, asyncio.TimeoutError, BleakError) as err:
            raise DfuError(f"{what} could not be sent: {err or 'timed out'}") from err

    async def _answer(self, timeout: float, waiting_for: str) -> bytes:
        try:
            return await asyncio.wait_for(self._answers.get(), timeout)
        except (TimeoutError, asyncio.TimeoutError) as err:
            raise NoAnswer(f"the watch didn't answer {waiting_for} within {timeout:g} s") from err

    async def _response(self, opcode: int, timeout: float = STEP_TIMEOUT) -> None:
        step = _STEPS[opcode]
        answer = await self._answer(timeout, f"the {step} step")
        _LOGGER.debug("DFU << %s (%s)", answer.hex(), step)
        if len(answer) < 3 or answer[0] != _RESPONSE or answer[1] != opcode:
            raise DfuError(f"unexpected answer {answer.hex()} to the {step} step")
        if answer[2] != _OK:
            reason = _ERRORS.get(answer[2], f"error {answer[2]:#04x}")
            raise DfuError(f"the {step} step failed: {reason}")

    async def _unsubscribe(self) -> None:
        """End the subscription to the watch's replies, so a Bluetooth proxy
        keeps none behind. Best-effort: a failure is only logged."""
        if not getattr(self._client, "is_connected", True):
            return
        try:
            await asyncio.wait_for(self._client.stop_notify(CONTROL_POINT_CHAR), UNSUBSCRIBE_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError, BleakError, OSError, ValueError) as err:
            _LOGGER.debug("DFU: couldn't end the subscription to the update replies: %s", err or type(err).__name__)

    async def _receipt(self, sent: int, confirmed: int) -> int:
        """The watch's receipt count for ``sent`` bytes, within STEP_TIMEOUT.
        A receipt that repeats ``confirmed`` (the last count that matched) is
        skipped: it was delivered twice on the way."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STEP_TIMEOUT
        while True:
            try:
                answer = await self._answer(
                    max(0.0, deadline - loop.time()),
                    f"with a receipt after {sent} of {len(self._package.image)} bytes",
                )
            except NoAnswer as err:
                raise PiecesLost(str(err), self._receipt_every) from err
            if len(answer) < 5 or answer[0] != _RECEIPT:
                raise DfuError(f"unexpected answer {answer.hex()} during the image")
            received = int.from_bytes(answer[1:5], "little")
            if received == confirmed and received != sent:
                _LOGGER.debug("DFU: skipped a repeated receipt for %d bytes", received)
                continue
            return received

    async def run(self) -> None:
        try:
            await asyncio.wait_for(
                self._client.start_notify(CONTROL_POINT_CHAR, self._on_notify), WRITE_TIMEOUT
            )
        except (TimeoutError, asyncio.TimeoutError) as err:
            raise DfuError("the watch didn't take the subscription to its update replies") from err
        except BleakError as err:
            raise _write_error("the subscription to the watch's update replies", err) from err
        try:
            await self._send()
        except BaseException:
            await self._unsubscribe()
            raise
        await self._unsubscribe()
        await self._control(bytes([_ACTIVATE]), response=False)

    async def _send(self) -> None:
        """Start to Validate (subscribed to the replies)."""
        image = self._package.image
        await self._control(bytes([_START, _APPLICATION]))
        await self._packet(bytes(8) + len(image).to_bytes(4, "little"), "the image size")
        await self._response(_START, START_TIMEOUT)
        await self._control(bytes([_INIT, 0x00]))
        await self._packet(self._package.init_packet, "the init packet")
        await self._control(bytes([_INIT, 0x01]))
        await self._response(_INIT)
        # Chosen only now: the link's MTU exchange has long finished.
        source = self._packet_size_source
        size = source if isinstance(source, int) else await source()
        self._packet_size = max(CHUNK, min(size, MAX_PACKET))
        self._receipt_every = self._receipt_every_set or (
            RECEIPT_EVERY_LARGE if self._packet_size > CHUNK else RECEIPT_EVERY
        )
        await self._control(bytes([_RECEIPT_REQUEST, self._receipt_every]))
        await self._control(bytes([_RECEIVE]))

        sent = 0
        confirmed = 0  # the bytes the watch's last receipt confirmed
        packets = 0
        self._progress(0, len(image))
        _LOGGER.debug(
            "DFU: sending the %d-byte image in %d-byte packets, a receipt every %d",
            len(image), self._packet_size, self._receipt_every,
        )
        while sent < len(image):
            chunk = image[sent : sent + self._packet_size]
            await self._packet(chunk, f"image packet {packets + 1}")
            sent += len(chunk)
            packets += 1
            if packets % self._receipt_every == 0 and sent < len(image):
                received = await self._receipt(sent, confirmed)
                if received != sent:
                    raise PiecesLost(f"the watch has {received} bytes of the {sent} sent", self._receipt_every)
                confirmed = received
                self._progress(sent, len(image))
        try:
            await self._response(_RECEIVE)
        except NoAnswer as err:  # the image never all arrived
            raise PiecesLost(str(err), self._receipt_every) from err
        self._progress(sent, len(image))

        await self._control(bytes([_VALIDATE]))
        await self._response(_VALIDATE, VALIDATE_TIMEOUT)


async def async_transfer(
    client: BleakClient,
    package: FirmwarePackage,
    progress: Progress,
    *,
    receipt_every: int | None = None,
    packet_size: PacketSize = CHUNK,
) -> None:
    """Send the package and have the watch restart into it. ``client`` is a
    connected BleakClient that no one else writes to meanwhile.

    ``packet_size``: bytes per image packet (CHUNK to MAX_PACKET), or an async
    function that gives it, called just before the image. ``receipt_every``:
    None picks RECEIPT_EVERY for CHUNK-byte packets and RECEIPT_EVERY_LARGE
    for larger ones."""
    if receipt_every is not None and not 1 <= receipt_every <= RECEIPT_EVERY_MAX:
        raise ValueError(f"receipt window {receipt_every} isn't 1 to {RECEIPT_EVERY_MAX}")
    await _Transfer(client, package, progress, receipt_every, packet_size).run()
