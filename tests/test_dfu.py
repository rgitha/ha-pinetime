"""The DFU zip check and the transfer, against InfiniTime's DFU service."""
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
