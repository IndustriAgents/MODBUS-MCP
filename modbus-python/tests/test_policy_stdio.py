"""The pilot's acceptance list, over stdio against the mock device."""

from __future__ import annotations

import json
import struct
import subprocess
import sys

import pytest
from test_stdio_integration import anyio_backend as anyio_backend
from test_stdio_integration import mock as mock
from test_stdio_integration import server, server_env

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


def holding(address, **fields):
    return {"unit": 1, "table": "holding", "address": address, **fields}


@pytest.fixture
def files(tmp_path):
    tags = tmp_path / "tags.json"
    tags.write_text(
        json.dumps(
            {
                "valve_position": {"address": 0},
                "trim": {"address": 9, "dtype": "uint16", "scale": 0.1},
            }
        )
    )
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "version": 2,
                "read_only": False,
                "audit": {"path": str(tmp_path / "audit.jsonl")},
                "control": {
                    "targets": [
                        {"target": {"tag": "valve_position"}, "min": 0, "max": 100},
                        {"target": {"tag": "trim"}, "max": 0.3},
                        {"target": holding(5), "enum": [0, 1, 2]},
                        {
                            "target": {"unit": 1, "table": "coil", "address": 0},
                            "enum": [True, False],
                        },
                        {"target": holding(40, dtype="float32"), "min": 0, "max": 60},
                    ]
                },
            }
        )
    )
    return {"REGISTER_MAP_FILE": str(tags), "MODBUS_POLICY_FILE": str(policy)}


async def valve(srv):
    result = await srv.call("read_values", source="holding", address=0, count=2)
    return result["data"]["registers"]


async def test_limits_hold_whichever_tool_is_used(mock, tmp_path, files) -> None:
    async with server(mock, tmp_path, MODBUS_WRITES_ENABLED="true", **files) as srv:

        async def write(target, **arguments):
            return await srv.call("write_values", target=target, **arguments)

        async def refused(reason, result):
            result = await result
            meta = result["meta"]
            assert (meta["reason"], meta["outcome"]) == (reason, "not_sent"), result
            assert meta["request_sent"] is False
            return result

        for value in (0, 100, 60):
            assert (await write("tag", name="valve_position", value=value))["success"]
        before = await valve(srv)
        assert before[0] == 60

        result = await refused("value_above_max", write("tag", name="valve_position", value=101))
        assert result["error"] == "Write refused: valve_position must be at most 100"
        await refused("value_above_max", write("holding", address=0, values=[101]))
        await refused("value_above_max", srv.call("write_register", address=0, value=101))
        await refused("target_not_allowed", write("holding", address=0, values=[50, 1]))
        await refused("target_not_allowed", write("holding", address=0, values=[50], slave_id=2))
        await refused(
            "value_unverifiable",
            srv.call("mask_write_register", address=0, and_mask=0, or_mask=5),
        )
        await refused(
            "value_above_max",
            write("holding_readwrite", read_address=0, read_count=1, write_address=0, values=[500]),
        )
        assert await valve(srv) == before

        await refused("value_unverifiable", write("holding", address=40, values=[0]))
        nan = list(struct.unpack(">HH", struct.pack(">f", float("nan"))))
        await refused("value_unverifiable", write("holding", address=40, values=nan))
        assert (await write("tag", name="trim", value=0.3))["success"]
        await refused("value_above_max", write("tag", name="trim", value=0.4))
        await refused("value_not_in_enum", write("holding", address=5, values=[3]))
        assert (await write("coils", address=0, values=[False]))["success"]

    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert {record["phase"] for record in records} == {"authorized", "result", "denied"}
    assert records[0]["targets"] == ["1/holding/0"]
    assert records[1]["outcome"] == "written"
    assert len(records[0]["policy_sha256"]) == 64
    assert not any("values" in record for record in records)


async def test_the_environment_switch_is_still_needed(mock, tmp_path, files) -> None:
    async with server(mock, tmp_path, **files) as srv:
        result = await srv.call("write_values", target="tag", name="valve_position", value=1)
        assert "MODBUS_WRITES_ENABLED" in result["error"]


async def test_unrestricted_writes_still_work_but_warn(mock, tmp_path) -> None:
    async with server(mock, tmp_path, MODBUS_WRITES_ENABLED="true") as srv:
        assert (await srv.call("write_register", address=0, value=50))["success"]
    stderr = (tmp_path / "server-stderr.log").read_text()
    assert "Writes are enabled without target" in stderr  # the log handler wraps the line


async def test_a_wrong_policy_stops_the_server(mock, tmp_path, files) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text(policy.read_text().replace("valve_position", "valve_positon"))
    done = subprocess.run(
        [sys.executable, "-m", "modbus_mcp"],
        env=server_env(mock, **files),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 2
    assert "control.targets[0].target: unknown tag 'valve_positon'" in done.stderr
    assert done.stdout == ""
