"""The DFU zip check and the transfer, against InfiniTime's DFU service."""
import asyncio
import os

import pytest

from custom_components.pinetime.aioinfinitime import dfu

from .conftest import FakeWatch, dfu_zip

IMAGE = os.urandom(1234)  # 62 packets, the last one 14 bytes


def test_crc16_matches_infinitimes():
    assert dfu.crc16(b"123456789") == 0x29B1  # CRC-16/CCITT-FALSE check value


def test_parse_package():
    package = dfu.parse_package(dfu_zip(IMAGE))
    assert package.image == IMAGE
    assert len(package.init_packet) == 14
    assert package.name == "app.bin"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"not a zip", "isn't an InfiniTime DFU zip"),
        (dfu_zip(IMAGE, crc=1), "doesn't match its init packet's CRC"),
        (dfu_zip(bytes(dfu.MAX_IMAGE + 1)), "the image is"),
        (dfu_zip(IMAGE, extra={"bootloader": {}}), "more than the application"),
    ],
)
def test_parse_package_refuses(data, reason):
    with pytest.raises(dfu.InvalidPackage, match=reason):
        dfu.parse_package(data)


async def _transfer(watch: FakeWatch, image: bytes = IMAGE):
    watch.is_connected = True
    progress: list[tuple[int, int]] = []
    await dfu.async_transfer(watch, dfu.parse_package(dfu_zip(image)), lambda s, t: progress.append((s, t)))
    return progress


async def test_transfer_sends_the_image_and_restarts_the_watch():
    watch = FakeWatch()
    progress = await _transfer(watch)
    assert watch.dfu.installed == IMAGE
    assert watch.dfu.every == dfu.RECEIPT_EVERY
    assert progress[0] == (0, len(IMAGE)) and progress[-1] == (len(IMAGE), len(IMAGE))
    assert len(progress) == 2 + 7  # start, a receipt per 8 of the 62 packets, end


async def test_transfer_whose_image_ends_on_a_receipt():
    watch = FakeWatch()
    image = os.urandom(20 * dfu.RECEIPT_EVERY * 2)
    await _transfer(watch, image)
    assert watch.dfu.installed == image


async def test_transfer_stops_when_a_packet_is_dropped():
    watch = FakeWatch()
    watch.dfu.lose_packet_at = 3  # the watch has 9 packets when 10 are sent: no receipt
    with pytest.raises(dfu.PiecesLost, match="didn't answer with a receipt after 160 of 1234 bytes") as lost:
        await _transfer(watch)
    assert lost.value.window == dfu.RECEIPT_EVERY
    assert watch.dfu.installed is None


async def test_errors_name_the_step():
    watch = FakeWatch()
    real_write = watch.dfu.write

    async def no_init_answer(uuid, data, response):
        if data == b"\x02\x01":
            return  # the watch never answers the init packet
        await real_write(uuid, data, response)

    watch.dfu.write = no_init_answer
    with pytest.raises(dfu.DfuError, match="didn't answer the Init packet step"):
        await _transfer(watch)



async def test_transfer_refused_when_updates_are_off():
    watch = FakeWatch()
    watch.dfu.disabled = True
    with pytest.raises(dfu.DfuDisabled):
        await _transfer(watch)


async def test_transfer_stops_on_a_crc_error():
    watch = FakeWatch()
    real_packet = watch.dfu._packet

    def damaged(data: bytes) -> None:  # the first image packet arrives changed
        if watch.dfu.state == "data" and watch.dfu.packets == 0:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        real_packet(data)

    watch.dfu._packet = damaged
    with pytest.raises(dfu.DfuError, match="CRC didn't match"):
        await _transfer(watch)
    assert watch.dfu.installed is None


async def test_transfer_refused_at_the_subscription():
    watch = FakeWatch()

    async def refuse(uuid, callback):
        raise dfu.BleakError("ATT error: Insufficient Authorization")

    watch.start_notify = refuse
    with pytest.raises(dfu.DfuDisabled):
        await _transfer(watch)


async def test_receipt_window_is_checked():
    watch = FakeWatch()
    watch.is_connected = True
    with pytest.raises(ValueError):
        await dfu.async_transfer(watch, dfu.parse_package(dfu_zip(IMAGE)), lambda s, t: None, receipt_every=0)


async def test_transfer_with_another_receipt_window():
    watch = FakeWatch()
    watch.is_connected = True
    progress = []
    await dfu.async_transfer(watch, dfu.parse_package(dfu_zip(IMAGE)), lambda s, t: progress.append(s), receipt_every=20)
    assert watch.dfu.installed == IMAGE and watch.dfu.every == 20
    assert len(progress) == 2 + 3  # receipts after 20, 40 and 60 packets


async def test_transfer_with_large_packets_across_flash_blocks():
    watch = FakeWatch()
    watch.large_dfu = True
    watch.is_connected = True
    image = os.urandom(1000)  # 253-byte packets cross the watch's 200-byte flash blocks

    async def size() -> int:
        return 253

    await dfu.async_transfer(watch, dfu.parse_package(dfu_zip(image)), lambda s, t: None, packet_size=size)
    assert watch.dfu.installed == image
    assert watch.dfu.packet_sizes == {253, 1000 - 3 * 253}
    assert watch.dfu.every == dfu.RECEIPT_EVERY_LARGE


def test_windows_step_down_by_a_quarter_of_the_first():
    assert [dfu.window_for_try(4, n) for n in (1, 2, 3)] == [4, 3, 2]
    assert [dfu.window_for_try(8, n) for n in (1, 2, 3)] == [8, 6, 4]
    assert [dfu.window_for_try(10, n) for n in (1, 2, 3)] == [10, 8, 6]
    assert [dfu.window_for_try(2, n) for n in (1, 2, 3)] == [2, 1, 1]
    assert [dfu.window_for_try(1, n) for n in (1, 2, 3)] == [1, 1, 1]


async def test_repeated_receipt_is_skipped():
    watch = FakeWatch()
    watch.dfu.every = 1
    watch.dfu.repeat_receipt_at = 3  # the third receipt arrives twice
    watch.is_connected = True
    package = dfu.parse_package(dfu_zip(IMAGE))
    await dfu.async_transfer(watch, package, lambda s, t: None, receipt_every=1)
    assert watch.dfu.installed == IMAGE


async def test_transfer_ends_the_subscription():
    watch = FakeWatch()
    await _transfer(watch)
    assert watch.dfu.unsubscribed == 1


async def test_failed_transfer_ends_the_subscription():
    watch = FakeWatch()
    watch.dfu.lose_packet_at = 3
    with pytest.raises(dfu.PiecesLost):
        await _transfer(watch)
    assert watch.dfu.unsubscribed == 1


def _zip_with_init(init: bytes) -> bytes:
    import io
    import json
    import zipfile

    manifest = {"manifest": {"application": {"bin_file": "app.bin", "dat_file": "app.dat"}}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("app.bin", IMAGE)
        archive.writestr("app.dat", init)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("init", "reason"),
    [
        (bytes(10), "the init packet is 10 bytes"),
        (bytes(8) + (3).to_bytes(2, "little") + bytes(4), "cut short"),  # 3 softdevices, room for 2
    ],
)
def test_bad_init_packets(init, reason):
    with pytest.raises(dfu.InvalidPackage, match=reason):
        dfu.parse_package(_zip_with_init(init))


def _failing_write(watch: FakeWatch, when, error):
    real_write = watch.dfu.write

    async def write(uuid, data, response):
        if when(uuid, data):
            if isinstance(error, float):
                await asyncio.sleep(error)
            else:
                raise error
        await real_write(uuid, data, response)

    watch.dfu.write = write


async def test_write_errors_name_what_failed(monkeypatch):
    watch = FakeWatch()
    _failing_write(watch, lambda uuid, data: data[:1] == b"\x01", dfu.BleakError("ATT error: unlikely"))
    with pytest.raises(dfu.DfuError, match="could not be sent: ATT error: unlikely"):
        await _transfer(watch)

    monkeypatch.setattr(dfu, "WRITE_TIMEOUT", 0.01)
    watch = FakeWatch()
    _failing_write(watch, lambda uuid, data: data[:1] == b"\x01", 0.1)
    with pytest.raises(dfu.DfuError, match="didn't acknowledge"):
        await _transfer(watch)


async def test_packet_write_failure():
    watch = FakeWatch()
    _failing_write(
        watch, lambda uuid, data: uuid == dfu.PACKET_CHAR and watch.dfu.state == "data",
        dfu.BleakError("disconnected"),
    )
    with pytest.raises(dfu.DfuError, match="could not be sent: disconnected"):
        await _transfer(watch)


async def test_unexpected_answers():
    watch = FakeWatch()
    real_packet = watch.dfu._packet

    def wrong_start_answer(data):
        if watch.dfu.state == "start":
            watch.dfu.state = "init"
            watch.dfu._send(0x10, 0x07, 0x01)  # an answer to another step
            return
        real_packet(data)

    watch.dfu._packet = wrong_start_answer
    with pytest.raises(dfu.DfuError, match="unexpected answer 100701"):
        await _transfer(watch)

    watch = FakeWatch()
    real_packet2 = watch.dfu._packet

    def wrong_receipt(data):
        real_packet2(data)
        if watch.dfu.state == "data" and watch.dfu.packets == 1:
            watch.dfu._send(0x10, 0x03, 0x06)  # no receipt: something else

    watch.dfu._packet = wrong_receipt
    with pytest.raises(dfu.DfuError, match="during the image"):
        await _transfer(watch)


async def test_receipt_counting_fewer_bytes():
    watch = FakeWatch()
    real_send = watch.dfu._send

    def short(*data, delay=0.0):
        if data[0] == 0x11:
            data = (0x11, (int.from_bytes(data[1], "little") - 20).to_bytes(4, "little"))
        real_send(*data, delay=delay)

    watch.dfu._send = short
    with pytest.raises(dfu.PiecesLost, match="the watch has 140 bytes of the 160 sent"):
        await _transfer(watch)


async def test_image_end_never_confirmed():
    watch = FakeWatch()
    real_send = watch.dfu._send
    watch.dfu._send = lambda *data, delay=0.0: None if data[:2] == (0x10, 0x03) else real_send(*data, delay=delay)
    with pytest.raises(dfu.PiecesLost):
        await _transfer(watch)


async def test_subscription_not_taken_or_not_ended(monkeypatch, caplog):
    monkeypatch.setattr(dfu, "WRITE_TIMEOUT", 0.01)
    watch = FakeWatch()

    async def slow(uuid, callback):
        await asyncio.sleep(0.1)

    watch.start_notify = slow
    with pytest.raises(dfu.DfuError, match="didn't take the subscription"):
        await _transfer(watch)

    caplog.set_level("DEBUG")
    watch = FakeWatch()

    async def refuse(uuid):
        raise dfu.BleakError("not subscribed")

    watch.stop_notify = refuse
    await _transfer(watch)
    assert "couldn't end the subscription" in caplog.text


async def test_no_unsubscribe_once_the_link_is_down():
    watch = FakeWatch()
    transfer = dfu._Transfer(watch, dfu.parse_package(dfu_zip(IMAGE)), lambda s, t: None, None, None)
    watch.is_connected = False
    await transfer._unsubscribe()
    assert watch.dfu.unsubscribed == 0


def _zip(entries: dict[str, bytes]) -> bytes:
    import io
    import json
    import zipfile

    manifest = {"manifest": {"application": {"bin_file": "app.bin", "dat_file": "app.dat"}}}
    entries = {"manifest.json": json.dumps(manifest).encode(), **entries}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        ({"manifest.json": b" " * (dfu.MAX_MANIFEST + 1)}, "the manifest is 16385 bytes"),
        ({"app.bin": bytes(dfu.MAX_IMAGE + 1), "app.dat": bytes(14)}, "the image is 475137 bytes"),
        ({"app.bin": IMAGE, "app.dat": bytes(dfu.CHUNK + 1)}, "the init packet is 21 bytes"),
    ],
)
def test_entries_too_large_are_refused_before_unpacking(entries, reason, monkeypatch):
    import zipfile

    read = zipfile.ZipFile.read
    unpacked: list[str] = []

    def tracked(self, name, pwd=None):
        unpacked.append(name)
        return read(self, name, pwd)

    monkeypatch.setattr(zipfile.ZipFile, "read", tracked)
    data = _zip(entries)
    with pytest.raises(dfu.InvalidPackage, match=reason):
        dfu.parse_package(data)
    too_large = {"manifest": "manifest.json", "image": "app.bin", "init": "app.dat"}[reason.split()[1]]
    assert too_large not in unpacked


def test_empty_image_is_refused():
    with pytest.raises(dfu.InvalidPackage, match="the image is empty"):
        dfu.parse_package(_zip({"app.bin": b"", "app.dat": bytes(14)}))


def test_entry_lying_about_its_size_fails():
    """zipfile unpacks no more than an entry says it holds, so a smaller
    declared size fails the entry's CRC instead of filling memory."""
    import struct

    data = bytearray(_zip({"app.bin": IMAGE, "app.dat": bytes(14)}))
    # app.bin's uncompressed size in the central directory, set to 100 bytes
    at = data.index(b"PK\x01\x02")
    while data[at + 46 : at + 53] != b"app.bin":
        at = data.index(b"PK\x01\x02", at + 4)
    struct.pack_into("<I", data, at + 24, 100)
    with pytest.raises(dfu.InvalidPackage, match="isn't an InfiniTime DFU zip.*CRC"):
        dfu.parse_package(bytes(data))
