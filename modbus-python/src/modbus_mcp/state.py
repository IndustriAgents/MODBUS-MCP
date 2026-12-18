import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from industriconnect_core import Policy

from .application.control import WriteControl
from .config import Settings, Tag
from .domain.ports import ModbusClientPort, ModbusTransportPort


@dataclass
class AppContext:
    """Per-server state, created by the lifespan once the device is connected."""

    modbus_client: ModbusClientPort
    settings: Settings = field(default_factory=Settings)
    tags: dict[str, Tag] = field(default_factory=dict)
    reconnect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    frames_sent: Callable[[], int] | None = None
    closing: Callable[[], bool] = lambda: False
    last_reply: Callable[[], bytes] | None = None
    quiet_until: float = 0.0
    control: WriteControl | None = None

    def __post_init__(self) -> None:
        if self.control is None:
            self.control = WriteControl(Policy(), self.settings, self.tags)


@dataclass
class OperationContext:
    app: AppContext
    info: Callable
    error: Callable
    transport: ModbusTransportPort
