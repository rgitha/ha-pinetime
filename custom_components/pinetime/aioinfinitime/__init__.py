"""aioinfinitime - Bluetooth client for watches running InfiniTime: readings,
the clock, notifications, weather, firmware installs over InfiniTime's DFU
service, and the HA Control service of InfiniTime HA."""
from . import dfu, protocol
from .dfu import (
    DfuDisabled,
    DfuError,
    FirmwarePackage,
    InvalidPackage,
    NoAnswer,
    PiecesLost,
    async_transfer,
    parse_package,
)
from .watch import (
    InfiniTimeWatch,
    LowBattery,
    NotConfirmed,
    NotConnected,
    Sensors,
    UnsupportedWatch,
    WatchBusy,
    WatchError,
)

__all__ = [
    "DfuDisabled",
    "DfuError",
    "FirmwarePackage",
    "InfiniTimeWatch",
    "InvalidPackage",
    "LowBattery",
    "NoAnswer",
    "NotConfirmed",
    "NotConnected",
    "PiecesLost",
    "Sensors",
    "UnsupportedWatch",
    "WatchBusy",
    "WatchError",
    "async_transfer",
    "dfu",
    "parse_package",
    "protocol",
]
