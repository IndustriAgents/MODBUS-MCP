"""The core's conformance kit against this server, over MCP, with an in-memory device."""

from __future__ import annotations

import json
from importlib.resources import files
from unittest import mock

import pytest
from anyio.from_thread import start_blocking_portal
from conftest import FakeClient
from industriconnect_core import PermitError, Policy
from industriconnect_core.testing import BoundaryCase, ConformanceTests, WriteCase
from mcp.shared.memory import create_connected_server_and_client_session

from modbus_mcp import cli
from modbus_mcp.config import Settings, parse_tag_map
from modbus_mcp.domain.operations import OPERATION_CLASSES
from modbus_mcp.infrastructure.control_context import _PERMIT

TAGS = {
    "valve": {"address": 0},
    "trim": {"address": 50, "dtype": "int16", "scale": 0.1},
    "pump": {"table": "coil", "address": 0},
}


class Session:
    def __init__(self, policy, lose_replies):
        self.device = FakeClient()
        self.device.drop_write_replies = lose_replies

        def make_client(settings, gate):
            self.device.trace_packet = gate
            return self.device

        self._patch = mock.patch.object(cli, "_make_client", make_client)
        self._patch.start()
        settings = Settings(writes_enabled=True, retry_backoff_base=0.0)
        server = cli.create_server((settings, parse_tag_map(TAGS)), Policy.from_dict(policy))
        self._portal_context = start_blocking_portal()
        self._portal = self._portal_context.__enter__()
        self._client_context = self._portal.wrap_async_context_manager(
            create_connected_server_and_client_session(server._mcp_server)
        )
        self._client = self._client_context.__enter__()

    def call(self, tool, arguments):
        result = self._portal.call(self._client.call_tool, tool, arguments)
        return json.loads(result.content[0].text)

    def sent(self):
        return len(self.device.sent_writes)

    def send(self, permit):
        async def through_the_gate():
            _PERMIT.set(permit)
            await self.device.write_register(0, 1)

        try:
            self._portal.call(through_the_gate)
        except cli.RequestNotSent as exc:
            raise PermitError(str(exc)) from exc

    def close(self):
        self._client_context.__exit__(None, None, None)
        self._portal_context.__exit__(None, None, None)
        self._patch.stop()


def holding(address, *values):
    return ("write_values", {"target": "holding", "address": address, "values": list(values)})


def tag(name, value):
    return ("write_values", {"target": "tag", "name": name, "value": value})


def fc23(address, *values):
    return (
        "write_values",
        {
            "target": "holding_readwrite",
            "read_address": 0,
            "read_count": 1,
            "write_address": address,
            "values": list(values),
        },
    )


class Adapter:
    def operations(self):
        contract = json.loads(files("modbus_mcp").joinpath("_contract/tools.json").read_text())
        names = set(contract["legacy"])
        for name, route in contract["routes"].items():
            names.update(route.get("options", {name: name}).values())
        return {name: OPERATION_CLASSES[name] for name in names}

    def write_cases(self):
        return [
            WriteCase(
                "write_registers",
                holding(0, 5),
                [("write_registers", {"address": 0, "values": [5]})],
            ),
            WriteCase("write_register", ("write_register", {"address": 0, "value": 5})),
            WriteCase("write_tag", tag("valve", 5), [("write_tag", {"name": "valve", "value": 5})]),
            WriteCase(
                "write_coils_bulk",
                ("write_values", {"target": "coils", "address": 0, "values": [True]}),
                [("write_coils_bulk", {"address": 0, "values": [True]}), tag("pump", True)],
            ),
            WriteCase("write_coil", ("write_coil", {"address": 0, "value": True})),
            WriteCase("readwrite_registers", fc23(0, 5)),
            WriteCase(
                "mask_write_register",
                ("mask_write_register", {"address": 0, "and_mask": 0, "or_mask": 5}),
            ),
        ]

    def boundary_cases(self):
        return [
            BoundaryCase(
                rule={"target": {"tag": "valve"}, "min": 10, "max": 100},
                at_min=tag("valve", 10),
                at_max=("write_register", {"address": 0, "value": 100}),
                below_min=holding(0, 9),
                above_max=fc23(0, 101),
                with_unlisted=holding(0, 50, 1),
            ),
            BoundaryCase(
                # Raw 3 at scale 0.1 is exactly 0.3, which it would not be as floats.
                rule={"target": {"tag": "trim"}, "min": -0.3, "max": 0.3},
                at_min=tag("trim", -0.3),
                at_max=holding(50, 3),
                below_min=holding(50, 65532),
                above_max=tag("trim", 0.4),
                with_unlisted=holding(49, 1, 1),
            ),
        ]

    def start(self, policy, *, lose_replies=False):
        return Session(policy, lose_replies)


class TestModbusConformance(ConformanceTests):
    adapter = Adapter()


@pytest.mark.parametrize("function", [5, 6, 15, 16, 22, 23, 8, 99])
@pytest.mark.parametrize("serial", [False, True])
def test_the_send_gate_needs_a_permit_for_anything_that_is_not_a_read(function, serial):
    gate = cli.SendGate(serial=serial)
    header = bytes(1 if serial else 7)
    with pytest.raises(cli.RequestNotSent, match="not authorized"):
        gate(True, header + bytes([function]))
    with pytest.raises(cli.RequestNotSent, match="not authorized"):
        gate(True, header)  # too short to tell
    assert gate.sent == 0
    gate(True, header + b"\x03")
    assert gate.sent == 1
