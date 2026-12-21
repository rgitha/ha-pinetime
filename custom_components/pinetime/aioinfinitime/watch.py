"""Bluetooth client for a PineTime running InfiniTime with HA Control.

Connection model, ported from the Atomberg integration's device code
(without its fan-only workarounds: the settle pause after connecting, the
Service Changed switch-off and notifications without subscribing):

* Every exchange runs inside one `_operation`: operations run one at a time,
  each whole. Re-entrant: the steps of an operation don't queue again.
* Connecting and disconnecting run under one `_connect_lock`, so a connect
  never overlaps a disconnect. The exchange itself also holds it, so the idle
  disconnect can't close the link mid-exchange.
* One connection attempt runs at a time (`CONNECT_ATTEMPTS`), as its own task:
  callers wait on it, shielded, for as long as they can, and the connect
  library's own timeout ends a failing one. The attempt includes setting the
  link up: reading Info, subscribing to Watch and waiting for the watch's
  Hello. A link that comes up after everyone stopped waiting is closed.
* Once the link is up, any failure (cancellation included) closes it again,
  so a failed attempt never leaves the watch connected. The same goes for an
  exchange that fails: its link is closed at once, never reused.
* A connect-on-demand link is closed as soon as an operation ends, unless
  another operation is already waiting for its turn: that one uses the link
  and closes it when it ends. The close takes the connect lock and rechecks
  that no operation started or queued meanwhile.
* A user request (one from the watch, or asked for in Home Assistant) gets a
  deadline: it must get its turn and the link, set up, within
  `CONNECT_TIMEOUT` of the request (a firmware install: `INSTALL_CONNECT_TIMEOUT`),
  or fail (`WatchBusy` / `NotConnected`).
  The attempt goes on, and a later request can join it. A background
  exchange waits for its turn, then gets `BACKGROUND_CONNECT_TIMEOUT` for the
  link, set up; if it is the only one waiting and the link isn't up by then,
  the attempt is cancelled. Background reads give way to a waiting user
  request. A request queued before a connection attempt failed fails at once.
* Each write must be acknowledged (its write response) within `ACK_TIMEOUT`;
  each read must answer within `READ_TIMEOUT`.
* After `STUCK_AFTER` failed attempts in a row while the watch is still heard,
  a warning says the adapter or proxy may need a restart.
* No connection starts within `RECONNECT_GAP` seconds of a link to the same
  watch going down, however it went down.

At the start of each operation, once the link is set up, the layout is sent
if the watch holds another layout ID. Commands the watch sends (those queued
while no link was up come straight after Hello) are handed to the command
callback with the layout ID the watch held when it sent them. When an
operation ends and no user request waits, the tiles' States go out: all of
them on a new link, then only those that changed since last sent.

`persistent=True` keeps the link open (never closed when idle). No
connection interval is asked for: the proxy sets that itself.

Stock InfiniTime (no HA Control service) links in basic mode: no Info, Hello,
layout or States; the stock services' readings, the clock, notifications,
weather, the alert and firmware installs work the same. Each new link reads
the watch's clock and sets it (and the time zone) only when it is off.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from logging import getLogger
from time import monotonic
from typing import NamedTuple, TypeVar

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakCharacteristicNotFoundError, BleakError

from . import dfu, protocol
from .protocol import Command, Hello, Layout, LayoutDone, TileState

_LOGGER = getLogger(__name__)

CONNECT_TIMEOUT = 5.0  # user request: get a turn and the link, set up, within this
BACKGROUND_CONNECT_TIMEOUT = 25.0  # background exchange: the link, set up, within this of its turn
INSTALL_CONNECT_TIMEOUT = 25.0  # firmware install: a turn and the link, set up, within this
ACK_TIMEOUT = 5.0  # a write's response, counted from its write
READ_TIMEOUT = 5.0  # a read, or a reply the watch notifies, counted from its start
CONNECT_ATTEMPTS = 1  # attempts per connection; the connect library's timeout ends one
STUCK_AFTER = 3  # failed attempts in a row, while heard, before a warning
RECONNECT_GAP = 0.2  # seconds after a link to a watch goes down before connecting again
TIME_TOLERANCE = 10.0  # seconds the watch's clock may be off before it is set
MIN_INSTALL_BATTERY = 20  # percent: below it, an install needs the watch on its charger

# When a link to each watch (by address) last went down, for RECONNECT_GAP.
_LINK_DOWN_AT: dict[str, float] = {}

T = TypeVar("T")


class WatchError(Exception):
    """Base class for the watch's errors."""


class NotConnected(WatchError):
    """The watch could not be reached, or the link failed."""


class WatchBusy(WatchError):
    """No turn within the request's deadline."""


class NotConfirmed(WatchError):
    """A write was not acknowledged, or a reply did not come."""


class UnsupportedWatch(WatchError):
    """The watch speaks another HA Control protocol version."""


class LowBattery(WatchError):
    """The battery is too low for a firmware install, and the watch isn't charging."""

    def __init__(self, level: int) -> None:
        super().__init__(f"the battery is at {level}%")
        self.level = level


def _note_link_down(address: str) -> None:
    _LINK_DOWN_AT[address.upper()] = monotonic()


def _reconnect_wait(address: str) -> float:
    down = _LINK_DOWN_AT.get(address.upper())
    return 0.0 if down is None else max(0.0, down + RECONNECT_GAP - monotonic())


class _LinkLimit(NamedTuple):
    deadline: float  # loop time
    budget: float  # seconds, for messages
    cancel_late: bool  # cancel the attempt if this is its only waiter


_link_limit: contextvars.ContextVar[_LinkLimit | None] = contextvars.ContextVar(
    "pinetime_link_limit", default=None
)

try:
    from bleak_retry_connector import establish_connection

    async def _raw_connect(
        dev: BLEDevice, on_disconnect: Callable[[BleakClient], None]
    ) -> BleakClient:
        return await establish_connection(
            BleakClient,
            dev,
            dev.address,
            disconnected_callback=on_disconnect,
            max_attempts=CONNECT_ATTEMPTS,
        )
except ImportError:  # pragma: no cover - standalone fallback

    async def _raw_connect(
        dev: BLEDevice, on_disconnect: Callable[[BleakClient], None]
    ) -> BleakClient:
        client = BleakClient(dev, disconnected_callback=on_disconnect)
        await client.connect()
        return client


@dataclass
class Sensors:
    """The stock services' values, None where a read failed or the watch
    has none."""

    battery: int | None = None
    heart_rate: int | None = None
    steps: int | None = None


LayoutProvider = Callable[[], Layout | None]
StatesProvider = Callable[[], dict[tuple[int, int], TileState]]
CommandCallback = Callable[[Command, int], None]  # command, layout ID it was sent under
LinkCallback = Callable[[bool], None]
ExchangeCallback = Callable[[bool], None]
ModeCallback = Callable[[bool], None]  # True: HA Control, False: stock InfiniTime
StatusCallback = Callable[[protocol.Status], None]
HeardRecently = Callable[[], str | None]
LocalNow = Callable[[], datetime]


def _local_now() -> datetime:
    return datetime.now().astimezone()


class InfiniTimeWatch:
    """A Bluetooth control session to one watch."""

    def __init__(
        self,
        device: BLEDevice,
        *,
        persistent: bool = False,
        heard_recently: HeardRecently | None = None,
        layout: LayoutProvider | None = None,
        states: StatesProvider | None = None,
        local_now: LocalNow | None = None,
    ) -> None:
        self._device = device
        self._local_now = local_now or _local_now
        self.persistent = persistent
        self._heard_recently = heard_recently
        self._layout_provider = layout
        self._states_provider = states

        self.info: protocol.Info | None = None
        self.ha_control: bool | None = None  # the last link found HA Control (None: no link yet)
        self.status: protocol.Status | None = None
        self.status_at: datetime | None = None  # when status was read or notified (UTC)
        self.layout_id: int | None = None  # the layout the watch holds, as last heard
        self.app_open: bool | None = None
        self.page_shown: int | None = None
        self.sensors = Sensors()
        self.firmware_version: str | None = None  # Device Information's firmware revision
        self._transfer_ended_at: float | None = None  # monotonic: a firmware transfer left unfinished
        self.last_read: float | None = None  # monotonic time battery, heart rate and steps were last read
        self.failed_status_reads = 0  # Status reads failed in a row (diagnostics)
        self.exchange_ok: bool | None = None  # did the last exchange succeed

        self._client: BleakClient | None = None
        self._command_callbacks: list[CommandCallback] = []
        self._link_callbacks: list[LinkCallback] = []
        self._exchange_callbacks: list[ExchangeCallback] = []
        self._mode_callbacks: list[ModeCallback] = []
        self._status_callbacks: list[StatusCallback] = []
        self._link_up = False

        # replies the watch notifies, waited for by the current step
        self._hello: asyncio.Future[Hello] | None = None
        self._layout_done: asyncio.Future[LayoutDone] | None = None

        # States sent on this link, per tile; None: none yet (send them all)
        self._sent_states: dict[tuple[int, int], bytes] | None = None

        # one operation at a time (re-entrant for the owning task)
        self._command_lock = asyncio.Lock()
        self._command_owner: asyncio.Task[object] | None = None
        self._user_waiting = 0  # user requests waiting: background reads give way
        self._ops_waiting = 0  # operations waiting for their turn: the link stays open

        # connecting and disconnecting
        self._connect_lock = asyncio.Lock()
        self._link_task: asyncio.Task[BleakClient] | None = None
        self._link_waiters = 0
        self._link_connecting = False
        self._link_failures = 0
        self._connect_failed_at: float | None = None  # loop time of the last failed connect
        # Why the saved list of the watch's services (HA's and the proxy's) is
        # out of date: cleared at the next link. None: not known to be.
        self._services_stale: str | None = None
        # The firmware the saved services were last cleared for: a reading
        # still missing after that is really missing, so it isn't cleared again.
        self._services_cleared_for: str | None = None
        self._stale_task: asyncio.Task[None] | None = None

        # link lifetime
        self._link_holds = 0
        self._disconnect_task: asyncio.Task[None] | None = None

    # ---------------------------------------------------------------- state
    @property
    def address(self) -> str:
        return self._device.address

    def set_ble_device(self, device: BLEDevice) -> None:
        """Use a newer BLEDevice for the next connect."""
        self._device = device

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def busy(self) -> bool:
        """An operation holds the link or waits for its turn."""
        return self._command_lock.locked() or self._ops_waiting > 0

    def add_command_callback(self, cb: CommandCallback) -> Callable[[], None]:
        """Call cb(command, layout_id) for each Command the watch sends."""
        self._command_callbacks.append(cb)
        return lambda: self._command_callbacks.remove(cb)

    def add_link_callback(self, cb: LinkCallback) -> Callable[[], None]:
        self._link_callbacks.append(cb)
        return lambda: self._link_callbacks.remove(cb)

    def add_exchange_callback(self, cb: ExchangeCallback) -> Callable[[], None]:
        self._exchange_callbacks.append(cb)
        return lambda: self._exchange_callbacks.remove(cb)

    def add_mode_callback(self, cb: ModeCallback) -> Callable[[], None]:
        """Call cb(ha_control) when a link finds HA Control, or finds it
        missing, unlike the link before."""
        self._mode_callbacks.append(cb)
        return lambda: self._mode_callbacks.remove(cb)

    def add_status_callback(self, cb: StatusCallback) -> Callable[[], None]:
        self._status_callbacks.append(cb)
        return lambda: self._status_callbacks.remove(cb)

    @property
    def has_status(self) -> bool:
        """The watch reports Status (HA Control firmware 1.16.0.6 and later)."""
        return bool(self.ha_control and self.info is not None and self.info.features & protocol.FEATURE_STATUS)

    def _set_mode(self, ha_control: bool) -> None:
        if ha_control == self.ha_control:
            return
        self.ha_control = ha_control
        if not ha_control:
            self.info = None
            self.status = None
        for cb in list(self._mode_callbacks):
            try:
                cb(ha_control)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("mode callback failed")

    def _set_status(self, status: protocol.Status) -> None:
        self.status = status
        self.status_at = datetime.now(timezone.utc)
        for cb in list(self._status_callbacks):
            try:
                cb(status)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("status callback failed")

    def _set_exchange_ok(self, ok: bool) -> None:
        if ok == self.exchange_ok:
            return
        self.exchange_ok = ok
        for cb in list(self._exchange_callbacks):
            try:
                cb(ok)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("exchange callback failed")

    def _set_link(self, up: bool) -> None:
        if up == self._link_up:
            return
        self._link_up = up
        for cb in list(self._link_callbacks):
            try:
                cb(up)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("link callback failed")

    def _on_notify(self, _char: object, data: bytearray) -> None:
        raw = bytes(data)
        _LOGGER.debug("%s << notify %s", self.address, raw.hex())
        message = protocol.decode_watch(raw)
        if isinstance(message, Hello):
            self.layout_id = message.layout_id
            self.app_open = message.app_open
            if self._hello is not None and not self._hello.done():
                self._hello.set_result(message)
        elif isinstance(message, LayoutDone):
            if message.complete:
                self.layout_id = message.layout_id
            if self._layout_done is not None and not self._layout_done.done():
                self._layout_done.set_result(message)
        elif isinstance(message, Command):
            layout_id = self.layout_id or 0
            for cb in list(self._command_callbacks):
                try:
                    cb(message, layout_id)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("command callback failed")
        elif isinstance(message, protocol.AppState):
            self.app_open = message.app_open
            self.page_shown = message.page_shown
        elif isinstance(message, protocol.Status):
            self._set_status(message)

    def _on_disconnect(self, client: BleakClient) -> None:
        _LOGGER.debug("%s disconnected", self.address)
        _note_link_down(self.address)
        if self._client is client:
            self._client = None
            self._sent_states = None
        self._set_link(False)

    # ------------------------------------------------------------ operation
    async def async_run(
        self,
        purpose: str,
        func: Callable[[], Awaitable[T]],
        *,
        user: bool,
        timeout: float = CONNECT_TIMEOUT,
    ) -> T:
        """Run ``func`` as one operation, with the link up and set up. A user
        request gets ``timeout`` for its turn and the link."""
        queued_at = asyncio.get_running_loop().time() if user else None
        async with self._operation(purpose, user=user, queued_at=queued_at, timeout=timeout):
            return await func()

    @contextlib.asynccontextmanager
    async def _operation(
        self,
        purpose: str,
        *,
        user: bool,
        queued_at: float | None = None,
        timeout: float = CONNECT_TIMEOUT,
    ) -> AsyncIterator[None]:
        """Run one exchange as a single operation. See module docstring."""
        if self._command_owner is not None and self._command_owner is asyncio.current_task():
            yield  # a step of the operation already in progress
            return
        loop = asyncio.get_running_loop()
        deadline: float | None = None
        if user:
            deadline = loop.time() + timeout
            self._user_waiting += 1  # background reads give way
        waiting = user
        self._ops_waiting += 1
        queued = True
        try:
            async with self._command_queue(deadline, timeout), self._holding_link():
                self._ops_waiting -= 1
                queued = False
                if waiting:
                    self._user_waiting -= 1
                    waiting = False
                if deadline is not None:
                    limit = _LinkLimit(deadline, timeout, cancel_late=False)
                else:
                    limit = _LinkLimit(
                        loop.time() + BACKGROUND_CONNECT_TIMEOUT,
                        BACKGROUND_CONNECT_TIMEOUT,
                        cancel_late=True,
                    )
                token = _link_limit.set(limit)
                try:
                    async with self._connect_lock:
                        failed_at = self._connect_failed_at
                        if queued_at is not None and failed_at is not None and failed_at >= queued_at:
                            raise NotConnected(
                                f"{self.address} could not be reached for an earlier request"
                            )
                        await self._open_connection(purpose)
                        try:
                            await self._send_layout_if_needed()
                            yield
                            await self._send_states_if_due()
                        except (Exception, asyncio.CancelledError) as err:
                            # The link may be stuck: never reuse it.
                            outcome = "cancelled" if isinstance(err, asyncio.CancelledError) else "failed"
                            _LOGGER.debug("%s: %s %s", self.address, purpose, outcome)
                            await self._cleanup_connection()
                            raise
                except Exception:
                    self._set_exchange_ok(False)
                    raise
                finally:
                    _link_limit.reset(token)
        finally:
            if waiting:
                self._user_waiting -= 1
            if queued:
                self._ops_waiting -= 1
                if not self.persistent:
                    self._schedule_idle_disconnect()

    @contextlib.asynccontextmanager
    async def _command_queue(
        self, deadline: float | None, timeout: float = CONNECT_TIMEOUT
    ) -> AsyncIterator[None]:
        if deadline is None:
            await self._command_lock.acquire()
        else:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                await asyncio.wait_for(self._command_lock.acquire(), remaining)
            except (TimeoutError, asyncio.TimeoutError) as err:
                raise WatchBusy(
                    f"{self.address} is busy with another exchange "
                    f"(no turn within {timeout:g} s)"
                ) from err
        self._command_owner = asyncio.current_task()
        try:
            yield
        finally:
            self._command_owner = None
            self._command_lock.release()

    @contextlib.asynccontextmanager
    async def _holding_link(self) -> AsyncIterator[None]:
        """Keep the link open until the operation ends; then close it at once
        (unless persistent, or another operation is waiting for its turn)."""
        self._link_holds += 1
        self._cancel_idle_disconnect()
        try:
            yield
        finally:
            self._link_holds -= 1
            if self._link_holds == 0 and not self.persistent:
                self._schedule_idle_disconnect()

    # ------------------------------------------------------------ link mgmt
    async def _open_connection(self, purpose: str) -> None:
        """Make sure the link is up and set up, within the operation's limit
        (``_link_limit``). Caller holds _connect_lock."""
        if self.connected:
            _link_limit.set(None)
            return

        limit = _link_limit.get()
        loop = asyncio.get_running_loop()
        wait = None if limit is None else max(0.0, limit.deadline - loop.time())
        _LOGGER.debug("%s: connecting (%s)", self.address, purpose)
        task = self._link()
        self._link_waiters += 1
        self._connect_lock.release()
        try:
            client = await asyncio.wait_for(asyncio.shield(task), wait)
        except UnsupportedWatch:
            raise
        except Exception as err:
            failed = True
            if isinstance(err, (TimeoutError, asyncio.TimeoutError)) and not task.done():
                budget = limit.budget if limit is not None else 0.0
                reason = f"no connection within {budget:g} s"
                if (
                    limit is not None
                    and limit.cancel_late
                    and self._link_waiters == 1
                    and not self._user_waiting
                    and self._link_connecting
                ):
                    reason += "; attempt cancelled"
                    task.cancel()
                    self._note_link_failure()
                elif limit is not None and limit.cancel_late and self._user_waiting:
                    reason += "; left to a waiting request"
                    failed = False
            elif isinstance(err, (TimeoutError, asyncio.TimeoutError)):
                reason = "the connection attempt timed out"
            else:
                reason = str(err) or type(err).__name__
            _LOGGER.debug("%s: failed to connect (%s): %s", self.address, purpose, reason)
            if failed:
                self._connect_failed_at = asyncio.get_running_loop().time()
            raise NotConnected(f"could not connect to {self.address}: {reason}") from err
        finally:
            self._link_waiters -= 1
            await self._connect_lock.acquire()

        if self._client is client and client.is_connected:
            _link_limit.set(None)  # another waiter took this link
            return
        self._client = client
        self._sent_states = None
        try:
            self._set_link(True)
            if not client.is_connected:
                raise NotConnected(f"{self.address} disconnected right after connecting")
            _link_limit.set(None)  # linked in time: later steps aren't held to it
        except BaseException:
            await self._cleanup_connection()
            raise

    def _link(self) -> asyncio.Task[BleakClient]:
        task = self._link_task
        if task is None or task.done():
            task = asyncio.get_running_loop().create_task(self._link_attempt())
            task.add_done_callback(self._on_link_done)
            self._link_task = task
        else:
            _LOGGER.debug("%s: joining the connection attempt in progress", self.address)
        return task

    async def _link_attempt(self) -> BleakClient:
        """One connection attempt, after the reconnect gap, and the link set
        up: Info read, Watch subscribed and the watch's Hello received. A
        failure or cancellation once connected closes the link."""
        wait = _reconnect_wait(self.address)
        if wait > 0:
            _LOGGER.debug("%s: waiting %.1f s after the last disconnect", self.address, wait)
            await asyncio.sleep(wait)
        client = await self._connect()
        if self._services_stale is not None and await self._clear_services(client):
            # Connect again, so the services are found afresh.
            await self._close_unused(client)
            wait = _reconnect_wait(self.address)
            if wait > 0:
                await asyncio.sleep(wait)
            client = await self._connect()
        try:
            if not client.is_connected:
                raise NotConnected(f"{self.address} disconnected right after connecting")
            _LOGGER.debug("%s: connected", self.address)
            await self._set_up_link(client)
        except BaseException as err:
            _LOGGER.debug("%s: setting the link up failed: %r", self.address, err)
            await self._close_unused(client)
            raise
        return client

    async def _connect(self) -> BleakClient:
        self._link_connecting = True
        try:
            return await _raw_connect(self._device, self._on_disconnect)
        finally:
            self._link_connecting = False

    @property
    def services_stale(self) -> str | None:
        """Why the saved services are out of date (cleared at the next link)."""
        return self._services_stale

    def _mark_services_stale(self, reason: str) -> None:
        if self._services_stale is None:
            _LOGGER.debug("%s: the saved services are out of date (%s)", self.address, reason)
        self._services_stale = reason

    async def _close_stale_link(self) -> None:
        try:
            async with self._connect_lock:
                if self._services_stale is not None:
                    await self._disconnect("the saved services are out of date")
        finally:
            self._stale_task = None

    async def _clear_services(self, client: BleakClient) -> bool:
        """Clear the saved list of the watch's services (in HA and in the
        proxy), so the next connect finds them afresh. True when cleared."""
        reason, self._services_stale = self._services_stale, None
        self._services_cleared_for = self.firmware_version
        clear = getattr(client, "clear_cache", None)
        if clear is None:
            _LOGGER.debug("%s: this connection can't clear its saved services", self.address)
            return False
        try:
            cleared = bool(await clear())
        except (BleakError, OSError) as err:
            _LOGGER.debug("%s: clearing the saved services failed: %s", self.address, err)
            return False
        _LOGGER.info("%s: cleared the saved list of the watch's services (%s)", self.address, reason)
        return cleared

    async def _set_up_link(self, client: BleakClient) -> None:
        if client.services.get_service(protocol.SERVICE_UUID) is None:
            _LOGGER.debug("%s: no HA Control service; stock InfiniTime", self.address)
            self._set_mode(False)
            await self._sync_time(client)
            return
        raw = bytes(await asyncio.wait_for(client.read_gatt_char(protocol.INFO_CHAR), READ_TIMEOUT))
        info = protocol.decode_info(raw)
        if info is None or info.version != protocol.PROTOCOL_VERSION:
            raise UnsupportedWatch(
                f"{self.address} speaks HA Control protocol "
                f"{'unknown' if info is None else info.version}, not {protocol.PROTOCOL_VERSION}"
            )
        self.info = info
        self.layout_id = info.layout_id
        loop = asyncio.get_running_loop()
        self._hello = loop.create_future()
        try:
            await asyncio.wait_for(
                client.start_notify(protocol.WATCH_CHAR, self._on_notify), READ_TIMEOUT
            )
            await asyncio.wait_for(asyncio.shield(self._hello), READ_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError) as err:
            raise NotConnected(f"{self.address}: no Hello within {READ_TIMEOUT:g} s") from err
        finally:
            self._hello = None
        self._set_mode(True)
        await self._sync_time(client)

    async def _sync_time(self, client: BleakClient) -> None:
        """Set the watch's clock if it is more than TIME_TOLERANCE off, and
        its time zone if it differs. A failure is only logged."""
        now = self._local_now()
        try:
            raw = bytes(await asyncio.wait_for(client.read_gatt_char(protocol.CURRENT_TIME_CHAR), READ_TIMEOUT))
            watch_time = protocol.decode_current_time(raw)
            local = now.replace(tzinfo=None, microsecond=0)
            off = None if watch_time is None else (watch_time - local).total_seconds()
            if off is None or abs(off) > TIME_TOLERANCE:
                _LOGGER.debug("%s: the watch's clock is off by %s s; setting it", self.address, off)
                await asyncio.wait_for(
                    client.write_gatt_char(
                        protocol.CURRENT_TIME_CHAR, protocol.encode_current_time(self._local_now()), response=True
                    ),
                    ACK_TIMEOUT,
                )
            offset = now.utcoffset()
            dst = now.dst()
            wanted = protocol.encode_local_time(
                int(offset.total_seconds()) if offset else 0, int(dst.total_seconds()) if dst else 0
            )
            zone = bytes(await asyncio.wait_for(client.read_gatt_char(protocol.LOCAL_TIME_CHAR), READ_TIMEOUT))
            if zone[:2] != wanted:
                _LOGGER.debug("%s: setting the watch's time zone (%s)", self.address, wanted.hex())
                await asyncio.wait_for(
                    client.write_gatt_char(protocol.LOCAL_TIME_CHAR, wanted, response=True), ACK_TIMEOUT
                )
        except (BleakError, TimeoutError, asyncio.TimeoutError, OSError) as err:
            _LOGGER.debug("%s: couldn't sync the clock: %s", self.address, err)

    def _on_link_done(self, task: asyncio.Task[BleakClient]) -> None:
        if task.cancelled():
            _note_link_down(self.address)
            return
        error = task.exception()
        if error is not None:
            _LOGGER.debug("%s: connection attempt ended without a link: %r", self.address, error)
            _note_link_down(self.address)
            if not isinstance(error, UnsupportedWatch):
                self._note_link_failure()
            return
        if self._link_failures >= STUCK_AFTER:
            _LOGGER.info("%s can be connected to again", self.address)
        self._link_failures = 0
        if self._link_waiters == 0:
            _LOGGER.debug("%s: connected after everyone stopped waiting; closing", self.address)
            asyncio.get_running_loop().create_task(self._close_unused(task.result()))

    async def _close_unused(self, client: BleakClient) -> None:
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: error closing an unused link: %s", self.address, err)
        finally:
            _note_link_down(self.address)

    def _note_link_failure(self) -> None:
        route = self._heard_recently() if self._heard_recently is not None else "the adapter"
        if route is None:
            self._link_failures = 0
            return
        self._link_failures += 1
        if self._link_failures == STUCK_AFTER:
            _LOGGER.warning(
                "%s is heard but can't be connected to (%d attempts in a row) through %s; "
                "if this continues, restart that adapter or proxy, or restart the watch",
                self.address, self._link_failures, route,
            )

    async def _cleanup_connection(self) -> None:
        client, self._client = self._client, None
        self._sent_states = None
        self._cancel_idle_disconnect()
        self._set_link(False)
        if client is None:
            return
        _LOGGER.debug("%s: closing the link after a failure", self.address)
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: error closing the link: %s", self.address, err)
        finally:
            _note_link_down(self.address)

    async def _disconnect(self, reason: str) -> None:
        client = self._client
        if client is None or not client.is_connected:
            return
        _LOGGER.debug("%s: disconnecting (%s)", self.address, reason)
        try:
            await client.disconnect()
        except (BleakError, OSError) as err:
            _LOGGER.debug("%s: error disconnecting: %s", self.address, err)
        finally:
            _note_link_down(self.address)
            if self._client is client:
                self._client = None
                self._sent_states = None
            self._set_link(False)

    def _cancel_idle_disconnect(self) -> None:
        task, self._disconnect_task = self._disconnect_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _schedule_idle_disconnect(self) -> None:
        if self._link_holds:
            return
        self._cancel_idle_disconnect()
        self._disconnect_task = asyncio.get_running_loop().create_task(self._idle_disconnect())

    async def _idle_disconnect(self) -> None:
        """Close the link as soon as no operation holds it or waits for it."""
        if not self.connected:
            return
        try:
            async with self._connect_lock:
                if self._link_holds or self._ops_waiting:
                    return  # it closes the link when it ends
                if self._disconnect_task is asyncio.current_task():
                    self._disconnect_task = None
                await self._disconnect("idle")
        except asyncio.CancelledError:
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: idle disconnect failed: %s", self.address, err)

    async def async_disconnect(self) -> None:
        self._cancel_idle_disconnect()
        async with self._connect_lock:
            await self._disconnect("requested")

    async def async_shutdown(self) -> None:
        """Unloading: stop a connection attempt in flight, then disconnect."""
        for task in (self._link_task, self._stale_task):
            if task is not None and not task.done():
                task.cancel()
        await self.async_disconnect()

    # ------------------------------------------------------------- exchanges
    async def write(self, payload: bytes) -> None:
        """One Host write, acknowledged within ACK_TIMEOUT. Never retried.
        Only inside an operation."""
        await self.write_char(protocol.HOST_CHAR, payload)

    async def write_char(self, char: str, payload: bytes, *, response: bool = True) -> None:
        """One write to ``char``, acknowledged within ACK_TIMEOUT (when
        ``response``). Never retried. Only inside an operation."""
        client = self._client
        if client is None:
            raise NotConnected(f"{self.address} not connected")
        if char == protocol.HOST_CHAR:
            _LOGGER.debug("%s >> %s", self.address, payload.hex())
        else:
            _LOGGER.debug("%s >> %s: %s", self.address, char[:8], payload.hex())
        try:
            await asyncio.wait_for(client.write_gatt_char(char, payload, response=response), ACK_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError) as err:
            raise NotConfirmed(
                f"{self.address} didn't acknowledge a write within {ACK_TIMEOUT:g} s"
            ) from err
        except Exception as err:
            raise NotConfirmed(f"{self.address}: a write could not be sent: {err}") from err
        self._set_exchange_ok(True)

    async def _read(self, char: str) -> bytes:
        client = self._client
        if client is None:
            raise NotConnected(f"{self.address} not connected")
        data = bytes(await asyncio.wait_for(client.read_gatt_char(char), READ_TIMEOUT))
        _LOGGER.debug("%s << read %s: %s", self.address, char[:8], data.hex())
        return data

    async def _send_layout_if_needed(self) -> None:
        """The layout, if the watch holds another layout ID. The watch
        answers Layout done; an incomplete layout fails the exchange."""
        if self._layout_provider is None or not self.ha_control:
            return
        layout = self._layout_provider()
        if layout is None or layout.layout_id == self.layout_id:
            return
        _LOGGER.debug(
            "%s: sending layout %08x (the watch holds %08x)",
            self.address, layout.layout_id, self.layout_id or 0,
        )
        self._layout_done = asyncio.get_running_loop().create_future()
        try:
            for message in layout.messages():
                await self.write(message)
            try:
                done = await asyncio.wait_for(asyncio.shield(self._layout_done), READ_TIMEOUT)
            except (TimeoutError, asyncio.TimeoutError) as err:
                raise NotConfirmed(f"{self.address}: no Layout done within {READ_TIMEOUT:g} s") from err
        finally:
            self._layout_done = None
        if not done.complete or done.layout_id != layout.layout_id:
            raise NotConfirmed(f"{self.address}: the layout arrived incomplete")
        self._sent_states = None  # the watch cleared its states

    async def _send_states_if_due(self) -> None:
        """At the end of an operation, unless a user request waits (it sends
        them instead): the States not yet sent on this link, or changed since."""
        if self._user_waiting or self._states_provider is None or not self.connected:
            return
        await self.send_states()

    async def send_states(self) -> None:
        """Every tile's State not sent on this link yet, or changed since.
        Only inside an operation."""
        if self._states_provider is None or not self.ha_control:
            return
        sent = self._sent_states if self._sent_states is not None else {}
        for (page, tile), state in sorted(self._states_provider().items()):
            message = protocol.encode_state(page, tile, state)
            if sent.get((page, tile)) == message:
                continue
            await self.write(message)
            sent[(page, tile)] = message
        self._sent_states = sent

    def states_pending(self) -> bool:
        """Some tile's State differs from what was last sent on this link
        (always True while no link is up: a new link sends them all)."""
        if self._states_provider is None or self.ha_control is False:
            return False
        if self._sent_states is None:
            return True
        return any(
            self._sent_states.get(key) != protocol.encode_state(key[0], key[1], state)
            for key, state in self._states_provider().items()
        )

    def layout_pending(self) -> bool:
        """The watch holds another layout ID than the one configured, as last
        heard (so the next operation sends the layout)."""
        if self._layout_provider is None or self.ha_control is False:
            return False
        layout = self._layout_provider()
        return layout is not None and layout.layout_id != self.layout_id

    async def async_read(
        self, *, user: bool = False, extra: Callable[[], Awaitable[None]] | None = None
    ) -> Sensors:
        """The background read: battery, heart rate, steps, the firmware
        version and Status (and, by being an operation, the layout and any
        missed States). ``extra`` runs at the end of the same operation (the
        weather, when due)."""

        async def read() -> Sensors:
            if not user and self._user_waiting:
                _LOGGER.debug("%s: background read gives way to a user request", self.address)
                return self.sensors
            try:
                battery = await self._read(protocol.BATTERY_LEVEL_CHAR)
                heart_rate = await self._read(protocol.HEART_RATE_CHAR)
                steps = await self._read(protocol.STEP_COUNT_CHAR)
                firmware = await self._read(protocol.FIRMWARE_REVISION_CHAR)
            except (TimeoutError, asyncio.TimeoutError) as err:
                raise NotConnected(f"{self.address}: no reply within {READ_TIMEOUT:g} s") from err
            sensors = Sensors(
                battery=battery[0] if battery else None,
                heart_rate=protocol.decode_heart_rate(heart_rate),
                steps=int.from_bytes(steps[:4], "little") if len(steps) >= 4 else None,
            )
            self.sensors = sensors
            version = firmware.split(b"\0", 1)[0].decode(errors="replace").strip() or None
            if self.firmware_version is not None and version != self.firmware_version:
                self._mark_services_stale(f"firmware changed from {self.firmware_version} to {version}")
            self.firmware_version = version
            self.last_read = monotonic()
            if self.has_status:
                await self._read_status()
            self._set_exchange_ok(True)
            if self._services_stale is not None and self._stale_task is None:
                # Close the link once this operation ends (also a kept link),
                # so the next one clears them.
                self._stale_task = asyncio.get_running_loop().create_task(self._close_stale_link())
            if extra is not None:
                await extra()
            return sensors

        return await self.async_run("read" if user else "background read", read, user=user)

    async def _read_status(self) -> None:
        """Status, as part of a read. A failure leaves the last status and is
        logged; a Status reading not found means the saved services are out
        of date (the watch's firmware changed)."""
        try:
            status = protocol.decode_status(await self._read(protocol.STATUS_CHAR))
        except (TimeoutError, asyncio.TimeoutError) as err:
            raise NotConnected(f"{self.address}: no reply within {READ_TIMEOUT:g} s") from err
        except BleakError as err:
            self.failed_status_reads += 1
            missing = isinstance(err, BleakCharacteristicNotFoundError) or "not found" in str(err).lower()
            if missing and self._services_cleared_for != self.firmware_version:
                self._mark_services_stale("the Status reading wasn't found")
            log = _LOGGER.warning if self.failed_status_reads == 1 else _LOGGER.debug
            log("%s: couldn't read the watch's status: %s", self.address, err)
            return
        self.failed_status_reads = 0
        if status is not None:
            self._set_status(status)

    async def async_check(self) -> protocol.Info | None:
        """Connect, set the link up and return Info (the setup flow); None
        for stock InfiniTime."""

        async def info() -> protocol.Info | None:
            return self.info

        return await self.async_run("check", info, user=True)

    async def async_send_notification(self, title: str, message: str) -> None:
        """A notification on the watch (its Alert Notification service)."""

        async def send() -> None:
            await self.write_char(protocol.NEW_ALERT_CHAR, protocol.encode_notification(title, message))

        await self.async_run("notification", send, user=True)

    async def async_alert(self) -> None:
        """Make the watch vibrate and show an alert (Immediate Alert, high)."""

        async def alert() -> None:
            await self.write_char(protocol.ALERT_LEVEL_CHAR, bytes([2]), response=False)

        await self.async_run("find the watch", alert, user=True)

    async def async_send_weather(self, messages: list[bytes]) -> None:
        """Weather messages (current weather, forecast), as a background
        exchange."""

        async def send() -> None:
            await self.write_weather(messages)

        await self.async_run("weather", send, user=False)

    async def write_weather(self, messages: list[bytes]) -> None:
        """Only inside an operation."""
        for message in messages:
            await self.write_char(protocol.WEATHER_CHAR, message)

    async def _check_battery(self) -> None:
        """Refuse an install below MIN_INSTALL_BATTERY unless the watch is
        charging or on its charger (as far as it reports: stock InfiniTime
        doesn't)."""
        level_raw = await self._read(protocol.BATTERY_LEVEL_CHAR)
        level = level_raw[0] if level_raw else None
        if level is None or level >= MIN_INSTALL_BATTERY:
            return
        if self.has_status:
            status = protocol.decode_status(await self._read(protocol.STATUS_CHAR))
            if status is not None:
                self._set_status(status)
                if status.charging or status.power_present:
                    _LOGGER.debug("%s: battery at %d%%, but the watch is charging", self.address, level)
                    return
        raise LowBattery(level)

    async def _ask_install_interval(self, client: BleakClient, interval: int) -> None:
        """Ask for ``interval`` (units of 1.25 ms) for the transfer, logged at
        debug. A refusal leaves the interval as it was (a proxy's hold
        interval) and the install goes on. A proxy reports a refusal only if
        it can't send the request: its Bluetooth chip answers after the proxy
        has replied, so a refusal there shows in the proxy's own log alone.
        The link ends with the install, so nothing is set back."""
        set_params = getattr(client, "set_connection_params", None)
        if set_params is None:
            _LOGGER.debug("%s: this Bluetooth client can't set connection parameters", self.address)
            return
        _LOGGER.debug(
            "%s: asking for a %g ms connection interval (%d) for the install",
            self.address, interval * 1.25, interval,
        )
        try:
            await asyncio.wait_for(
                set_params(
                    interval,
                    interval,
                    dfu.INSTALL_LATENCY,
                    dfu.INSTALL_SUPERVISION_TIMEOUT,
                ),
                READ_TIMEOUT,
            )
        except (BleakError, TimeoutError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.debug(
                "%s: connection interval %d refused; the install goes on at the current interval: %s",
                self.address, interval, err or type(err).__name__,
            )

    async def _dfu_packet_size(self, client: BleakClient) -> int:
        """Bytes per image packet: the smaller of the ATT MTU as the watch has
        it (read from Info now) and as Home Assistant's client has it, minus
        3, if the watch takes large packets; dfu.CHUNK otherwise. Both MTUs
        are logged at debug."""
        info: protocol.Info | None = None
        if not self.ha_control:
            _LOGGER.debug("%s: stock InfiniTime takes 20-byte packets", self.address)
            return dfu.CHUNK
        try:
            info = protocol.decode_info(await self._read(protocol.INFO_CHAR))
        except (BleakError, TimeoutError, asyncio.TimeoutError) as err:
            _LOGGER.debug("%s: couldn't read Info for the packet size: %s", self.address, err)
        large = info is not None and bool(info.features & protocol.FEATURE_LARGE_DFU_PACKETS)
        watch_mtu = info.mtu if info is not None else None
        client_mtu = getattr(client, "mtu_size", None)
        _LOGGER.debug(
            "%s: ATT MTU %s on the watch, %s in Home Assistant; large packets %s",
            self.address, watch_mtu, client_mtu, "taken" if large else "not taken",
        )
        if not large or not watch_mtu or not isinstance(client_mtu, int):
            return dfu.CHUNK
        return max(dfu.CHUNK, min(watch_mtu, client_mtu, dfu.MAX_PACKET + 3) - 3)

    async def _wait_for_unfinished_transfer(self) -> None:
        """Wait until the watch has cleared a transfer that ended unfinished
        (dfu.RESET_WAIT after it ended)."""
        if self._transfer_ended_at is None:
            return
        wait = self._transfer_ended_at + dfu.RESET_WAIT - monotonic()
        if wait > 0:
            _LOGGER.info("%s: waiting %.0f s for the watch to clear the unfinished update", self.address, wait)
            await asyncio.sleep(wait)

    async def async_install_firmware(
        self,
        package: dfu.FirmwarePackage,
        progress: dfu.Progress,
        *,
        receipt_every: int | None = None,
        interval: int = dfu.INSTALL_INTERVAL,
        on_stage: Callable[[str, int], None] | None = None,
    ) -> None:
        """Send a firmware package over the DFU service (see _install_once).
        When pieces are lost on the way, it starts again from the beginning
        with a receipt window 25% of the first one smaller, up to dfu.INSTALL_TRIES tries in
        all; the watch remains on its firmware meanwhile. ``on_stage`` gets
        ("sending", try) as each try starts and ("waiting", try) after a try
        lost pieces, while the watch clears it."""
        window = receipt_every
        first: int | None = None  # the first try's window, which the steps follow
        windows: list[int] = []
        for attempt in range(1, dfu.INSTALL_TRIES + 1):
            if on_stage is not None:
                on_stage("sending", attempt)
            try:
                await self._install_once(package, progress, receipt_every=window, interval=interval)
            except dfu.PiecesLost as err:
                windows.append(err.window)
                if attempt == dfu.INSTALL_TRIES:
                    tried = ", ".join(str(w) for w in windows)
                    raise dfu.PiecesLost(
                        f"pieces were lost on all {attempt} tries (receipt windows {tried}): {err}", err.window
                    ) from err
                first = first or err.window
                window = dfu.window_for_try(first, attempt + 1)
                _LOGGER.info(
                    "%s: firmware install try %d of %d lost pieces with a receipt window of %d (%s); "
                    "trying again from the start with a window of %d",
                    self.address, attempt, dfu.INSTALL_TRIES, err.window, err, window,
                )
                if on_stage is not None:
                    on_stage("waiting", attempt)
                await self._wait_for_unfinished_transfer()
            else:
                if attempt > 1:
                    _LOGGER.info(
                        "%s: firmware install went through on try %d with a receipt window of %s",
                        self.address, attempt, window,
                    )
                return

    async def _install_once(
        self,
        package: dfu.FirmwarePackage,
        progress: dfu.Progress,
        *,
        receipt_every: int | None,
        interval: int,
    ) -> None:
        """Send a firmware package over the DFU service as one operation, as a
        user request with INSTALL_CONNECT_TIMEOUT, with ``interval`` (units of
        1.25 ms) asked for. Image packets are as large as the link and the
        watch take (see _dfu_packet_size); ``receipt_every`` None lets the
        transfer pick the receipt window for that size. The watch restarts into it, so the link is closed at the end and
        the firmware version is read again with the next read.

        After a transfer that ended unfinished (failed or cancelled), the
        watch ignores a new one for dfu.RESET_WAIT, so the next install
        waits that long first."""
        await self._wait_for_unfinished_transfer()

        async def install() -> None:
            client = self._client
            if client is None:
                raise NotConnected(f"{self.address} not connected")
            await self._check_battery()
            _LOGGER.info("%s: installing %s", self.address, package.name)
            await self._ask_install_interval(client, interval)

            async def packet_size() -> int:
                return await self._dfu_packet_size(client)

            try:
                await dfu.async_transfer(
                    client, package, progress, receipt_every=receipt_every, packet_size=packet_size
                )
            except BaseException:
                self._transfer_ended_at = monotonic()  # the watch still holds it, for 10 s
                raise
            self._transfer_ended_at = None
            self._mark_services_stale("new firmware installed")
            self.firmware_version = None
            loop = asyncio.get_running_loop()
            give_up = loop.time() + dfu.RESTART_WAIT
            while client.is_connected and loop.time() < give_up:
                await asyncio.sleep(0.5)  # the watch takes the last step, then restarts
            await self._disconnect("the watch restarts into the new firmware")

        await self.async_run("firmware install", install, user=True, timeout=INSTALL_CONNECT_TIMEOUT)
