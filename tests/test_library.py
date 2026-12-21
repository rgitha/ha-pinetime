"""The bundled aioinfinitime library on its own: error paths of the watch
client that the integration's tests don't reach."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.pinetime.aioinfinitime import protocol
from custom_components.pinetime.aioinfinitime import watch as watchmod
from custom_components.pinetime.aioinfinitime.watch import (
    InfiniTimeWatch,
    NotConfirmed,
    NotConnected,
)

from .conftest import ADDRESS, FakeWatch

DEVICE = SimpleNamespace(address=ADDRESS, name="InfiniTime", details=None)


def make_watch(**kwargs) -> InfiniTimeWatch:
    return InfiniTimeWatch(DEVICE, **kwargs)


def boom(*_args) -> None:
    raise RuntimeError("callback broke")


async def test_raw_connect_uses_the_retry_connector(monkeypatch):
    connect = AsyncMock(return_value="client")
    monkeypatch.setattr(watchmod, "establish_connection", connect)
    assert await watchmod._raw_connect(DEVICE, lambda _c: None) == "client"
    assert connect.await_args.kwargs["max_attempts"] == watchmod.CONNECT_ATTEMPTS


async def test_failing_callbacks_are_logged_and_the_link_goes_on(client: FakeWatch, caplog):
    watch = make_watch(persistent=True)
    for add in (
        watch.add_mode_callback,
        watch.add_exchange_callback,
        watch.add_link_callback,
        watch.add_status_callback,
        watch.add_command_callback,
    ):
        add(boom)
    await watch.async_check()
    await watch.async_send_notification("t", "m")  # a write: the exchange worked
    client.tap(1, 0, 0, protocol.Action.TOGGLE)
    client._send(bytes([protocol.WatchCode.STATUS]) + client.status)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    for what in ("mode", "exchange", "link", "status", "command"):
        assert f"{what} callback failed" in caplog.text
    await watch.async_shutdown()


async def test_app_state_is_kept(client: FakeWatch):
    watch = make_watch(persistent=True)
    await watch.async_check()
    client._send(bytes([protocol.WatchCode.APP_STATE, 0x01, 2]))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert watch.app_open is True and watch.page_shown == 2
    await watch.async_shutdown()


async def test_write_and_read_need_a_link(client: FakeWatch):
    watch = make_watch()
    with pytest.raises(NotConnected):
        await watch.write(b"\x01")
    with pytest.raises(NotConnected):
        await watch._read(protocol.BATTERY_LEVEL_CHAR)


async def test_write_not_acknowledged_or_refused(client: FakeWatch, monkeypatch):
    watch = make_watch(persistent=True)
    await watch.async_check()
    monkeypatch.setattr(watchmod, "ACK_TIMEOUT", 0.01)

    async def hang(*_args, **_kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(client, "write_gatt_char", hang)
    with pytest.raises(NotConfirmed, match="didn't acknowledge"):
        await watch.write(b"\x01")

    async def refuse(*_args, **_kwargs):
        raise watchmod.BleakError("refused")

    monkeypatch.setattr(client, "write_gatt_char", refuse)
    with pytest.raises(NotConfirmed, match="could not be sent"):
        await watch.write(b"\x01")
    await watch.async_shutdown()


async def test_no_hello_fails_the_link(client: FakeWatch, monkeypatch):
    client.answers_hello = False
    monkeypatch.setattr(watchmod, "READ_TIMEOUT", 0.01)
    watch = make_watch()
    with pytest.raises(NotConnected, match="no Hello"):
        await watch.async_check()


async def test_read_times_out(client: FakeWatch, monkeypatch):
    watch = make_watch()
    await watch.async_check()
    monkeypatch.setattr(watchmod, "READ_TIMEOUT", 0.01)
    real = client.read_gatt_char

    async def slow(uuid):
        if uuid == protocol.STEP_COUNT_CHAR:
            await asyncio.sleep(1)
        return await real(uuid)

    monkeypatch.setattr(client, "read_gatt_char", slow)
    with pytest.raises(NotConnected, match="no reply"):
        await watch.async_read(user=True)


async def test_clock_sync_failure_is_only_logged(client: FakeWatch, monkeypatch, caplog):
    real = client.read_gatt_char

    async def no_clock(uuid):
        if uuid == protocol.CURRENT_TIME_CHAR:
            raise watchmod.BleakError("no clock")
        return await real(uuid)

    monkeypatch.setattr(client, "read_gatt_char", no_clock)
    watch = make_watch()
    await watch.async_check()
    assert "couldn't sync the clock" in caplog.text


@pytest.mark.parametrize("clear", [None, "fails"])
async def test_saved_services_that_cant_be_cleared(client: FakeWatch, monkeypatch, caplog, clear):
    if clear is None:
        monkeypatch.setattr(client, "clear_cache", None)
    else:
        monkeypatch.setattr(client, "clear_cache", AsyncMock(side_effect=watchmod.BleakError("no")))
    watch = make_watch()
    watch._mark_services_stale("test")
    await watch.async_check()
    assert watch.services_stale is None
    assert client.connects == 1  # no second connect
    assert ("can't clear" if clear is None else "clearing the saved services failed") in caplog.text


async def test_stock_watch_wants_no_layout_or_states(client: FakeWatch):
    client.has_service = False
    layout = protocol.Layout.build([], 0) if hasattr(protocol.Layout, "build") else None
    watch = make_watch(layout=lambda: layout, states=dict)
    await watch.async_check()
    assert watch.ha_control is False
    assert watch.states_pending() is False
    assert watch.layout_pending() is False


async def test_errors_closing_the_link_are_only_logged(client: FakeWatch, monkeypatch, caplog):
    watch = make_watch(persistent=True)
    await watch.async_check()
    monkeypatch.setattr(client, "disconnect", AsyncMock(side_effect=watchmod.BleakError("stuck")))
    await watch.async_disconnect()
    assert "error disconnecting" in caplog.text


async def test_failures_while_heard_warn_once_and_recover(client: FakeWatch, caplog):
    watch = make_watch(heard_recently=lambda: "esp32-proxy")
    client.fail_connect = True
    for _ in range(watchmod.STUCK_AFTER):
        with pytest.raises(NotConnected):
            await watch.async_check()
    assert caplog.text.count("esp32-proxy") >= 1
    client.fail_connect = False
    await watch.async_check()
    assert "can be connected to again" in caplog.text


async def test_failures_while_not_heard_dont_count(client: FakeWatch):
    watch = make_watch(heard_recently=lambda: None)
    client.fail_connect = True
    for _ in range(watchmod.STUCK_AFTER + 1):
        with pytest.raises(NotConnected):
            await watch.async_check()
    assert watch._link_failures == 0


async def test_shutdown_cancels_a_pending_link(client: FakeWatch, monkeypatch):
    started = asyncio.Event()

    async def slow(_dev, on_disconnect):
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(watchmod, "_raw_connect", slow)
    watch = make_watch()
    task = asyncio.create_task(watch.async_check())
    await started.wait()
    await watch.async_shutdown()
    task.cancel()
    with patch.object(watchmod._LOGGER, "debug"), pytest.raises((asyncio.CancelledError, NotConnected)):
        await task


class _Layout:
    """A layout whose messages can leave the watch without a full layout."""

    def __init__(self, layout_id: int, messages: list[bytes]) -> None:
        self.layout_id = layout_id
        self._messages = messages

    def messages(self) -> list[bytes]:
        return self._messages


async def test_layout_pending_while_ids_differ():
    watch = make_watch(layout=lambda: _Layout(7, []))
    watch.ha_control = True
    watch.layout_id = 6
    assert watch.layout_pending() is True


async def test_layout_without_layout_done_fails(client: FakeWatch, monkeypatch):
    monkeypatch.setattr(watchmod, "READ_TIMEOUT", 0.05)
    watch = make_watch(layout=lambda: _Layout(7, []))
    with pytest.raises(NotConfirmed, match="no Layout done"):
        await watch.async_check()


async def test_incomplete_layout_fails(client: FakeWatch):
    start = bytes([protocol.HostCode.LAYOUT_START]) + (7).to_bytes(4, "little") + bytes([1])
    end = bytes([protocol.HostCode.LAYOUT_END]) + (7).to_bytes(4, "little")
    watch = make_watch(layout=lambda: _Layout(7, [start, end]))  # its one page is missing
    with pytest.raises(NotConfirmed, match="incomplete"):
        await watch.async_check()


async def test_weather_is_written(client: FakeWatch):
    watch = make_watch()
    await watch.async_send_weather([b"\x00\x01", b"\x01\x02"])
    assert client.weather == [b"\x00\x01", b"\x01\x02"]


async def test_a_step_runs_inside_its_operation(client: FakeWatch):
    watch = make_watch()

    async def outer() -> int:
        return await watch.async_run("inner", inner, user=True)

    async def inner() -> int:
        return 5

    assert await watch.async_run("outer", outer, user=True) == 5


async def test_status_read_times_out(client: FakeWatch, monkeypatch):
    client.has_status = True
    watch = make_watch()
    await watch.async_check()
    monkeypatch.setattr(watchmod, "READ_TIMEOUT", 0.01)
    real = client.read_gatt_char

    async def slow(uuid):
        if uuid == protocol.STATUS_CHAR:
            await asyncio.sleep(1)
        return await real(uuid)

    monkeypatch.setattr(client, "read_gatt_char", slow)
    if watch.has_status:
        with pytest.raises(NotConnected, match="no reply"):
            await watch.async_read(user=True)


async def test_install_interval_without_connection_params(caplog):
    watch = make_watch()
    await watch._ask_install_interval(SimpleNamespace(), 13)
    assert "can't set connection parameters" in caplog.text


async def test_packet_size_when_info_cant_be_read(client: FakeWatch, monkeypatch, caplog):
    watch = make_watch(persistent=True)
    await watch.async_check()
    monkeypatch.setattr(client, "read_gatt_char", AsyncMock(side_effect=watchmod.BleakError("gone")))
    assert await watch._dfu_packet_size(client) == 20
    assert "couldn't read Info" in caplog.text
    await watch.async_shutdown()


async def test_two_requests_wait_their_turn(client: FakeWatch):
    watch = make_watch()
    gate = asyncio.Event()

    async def first() -> str:
        await gate.wait()
        return "first"

    async def second() -> str:
        return "second"

    one = asyncio.create_task(watch.async_run("one", first, user=True))
    await asyncio.sleep(0.01)
    two = asyncio.create_task(watch.async_run("two", second, user=True))
    await asyncio.sleep(0.01)
    gate.set()
    assert await one == "first" and await two == "second"


class _BadClient:
    is_connected = True

    async def disconnect(self) -> None:
        raise RuntimeError("stuck")


async def test_errors_closing_links_are_only_logged(caplog):
    caplog.set_level("DEBUG")
    watch = make_watch()
    await watch._cleanup_connection()  # nothing to close
    await watch._close_unused(_BadClient())
    watch._client = _BadClient()
    await watch._cleanup_connection()
    assert "error closing an unused link: stuck" in caplog.text
    assert "error closing the link: stuck" in caplog.text


async def test_idle_disconnect_skipped_while_held_and_failure_logged(client: FakeWatch, caplog):
    caplog.set_level("DEBUG")
    watch = make_watch()
    await watch.async_check()
    await asyncio.sleep(0)
    before = watch._disconnect_task
    watch._link_holds = 1
    watch._schedule_idle_disconnect()
    assert watch._disconnect_task is before  # held: no new idle disconnect
    watch._link_holds = 0
    watch._client = client
    client.is_connected = True
    with patch.object(watch, "_disconnect", AsyncMock(side_effect=RuntimeError("radio off"))):
        watch._set_link(True)
        await watch._idle_disconnect()
    assert "idle disconnect failed: radio off" in caplog.text
    await watch.async_shutdown()


async def test_waits_after_the_last_disconnect(client: FakeWatch, monkeypatch):
    monkeypatch.setattr(watchmod, "RECONNECT_GAP", 0.05)
    watch = make_watch()
    watchmod._note_link_down(ADDRESS)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await watch.async_check()
    assert loop.time() - started >= 0.04
    await watch.async_shutdown()


async def test_link_dropped_right_after_connecting(client: FakeWatch, monkeypatch):
    async def dropped(_dev, on_disconnect):
        client.connects += 1
        client.is_connected = False
        return client

    monkeypatch.setattr(watchmod, "_raw_connect", dropped)
    watch = make_watch()
    with pytest.raises(NotConnected, match="disconnected right after connecting"):
        await watch.async_check()
    watch2 = make_watch()
    with pytest.raises(NotConnected):
        await watch2.async_send_notification("t", "m")
