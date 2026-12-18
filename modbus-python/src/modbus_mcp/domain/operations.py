"""What each operation in the contract can do to the device."""

from industriconnect_core import OperationClass

from .model import WRITE_TOOLS

_READS = (
    "read_register",
    "read_multiple_holding_registers",
    "read_input_registers",
    "read_coils",
    "read_discrete_inputs",
    "read_holding_typed",
    "read_input_typed",
    "read_tag",
    "read_device_information",
    "list_tags",
    "ping",
    "get_connection_status",
)

# An operation missing here has no class, and the guard refuses it.
OPERATION_CLASSES: dict[str, OperationClass] = {
    **dict.fromkeys(_READS, OperationClass.OBSERVE),
    **dict.fromkeys(WRITE_TOOLS, OperationClass.CONTROL),
}
