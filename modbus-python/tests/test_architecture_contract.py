"""Contract, authorization, audit and concurrency regressions (no device needed)."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from industriconnect_core import Effect, OperationClass, Policy
from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP

from modbus_mcp.domain.operations import OPERATION_CLASSES
from modbus_mcp.protocol.contract import ContractBoundary, as_result, envelope_of, install_contract


def run(coro):
    return asyncio.run(coro)


def boundary(policy=None):
    calls = []

    async def call(name, arguments):
        calls.append((name, arguments))
        return as_result({"success": True, "data": arguments, "error": None, "meta": {}})

    b = ContractBoundary(SimpleNamespace(call_tool=call), policy or Policy())
    return b, calls


def sample(schema):
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        return sample(schema["anyOf"][0])
    kind = schema.get("type")
    if kind == "object":
        return {k: sample(schema["properties"][k]) for k in schema.get("required", [])}
    if kind == "array":
        return [sample(schema.get("items", {})) for _ in range(max(1, schema.get("minItems", 0)))]
    if kind in ("integer", "number"):
        return schema.get("minimum", 1)
    if kind == "boolean":
        return True
    if kind == "null":
        return None
    return "example"


def test_bundled_contract_matches_repository_and_is_valid():
    b, _ = boundary()
    root = Path(__file__).resolve().parents[2]
    assert b.contract == json.loads((root / "contract/tools.json").read_text())
    assert len(b.tools) == len(b.contract["tools"])
    for tool in b.tools.values():
        Draft202012Validator.check_schema(tool["inputSchema"])
        assert tool["description"]
    Draft202012Validator.check_schema(b.contract["resultSchema"])


def test_each_consolidated_mode_routes_once_with_selector_removed():
    b, calls = boundary()
    for name, route in b.contract["routes"].items():
        if "selector" not in route:
            continue
        for variant in b.tools[name]["inputSchema"]["oneOf"]:
            args = sample(variant)
            Draft202012Validator(b.tools[name]["inputSchema"]).validate(args)
            before = len(calls)
            value = envelope_of(run(b.call_tool(name, args)))
            assert value["success"], value
            assert len(calls) == before + 1
            selector = route["selector"]
            assert calls[-1] == (
                route["options"][args[selector]],
                {k: v for k, v in args.items() if k != selector},
            )


def test_every_operation_in_the_contract_has_a_class_matching_its_annotation():
    b, _ = boundary()
    for name, route in b.contract["routes"].items():
        read_only = b.tools[name]["annotations"].get("readOnlyHint", False)
        for operation in route.get("options", {name: route.get("handler")}).values():
            expected = OperationClass.OBSERVE if read_only else OperationClass.CONTROL
            assert OPERATION_CLASSES[operation] is expected, operation
    assert b.contract["legacy"].keys() <= OPERATION_CLASSES.keys()


def test_unknown_mode_and_extra_arguments_never_dispatch():
    b, calls = boundary()
    for name, route in b.contract["routes"].items():
        if "selector" not in route:
            continue
        bad = {route["selector"]: "not-a-mode"}
        assert envelope_of(run(b.call_tool(name, bad)))["success"] is False
        good = sample(b.tools[name]["inputSchema"]["oneOf"][0])
        good["misspelled_parameter"] = 1
        assert envelope_of(run(b.call_tool(name, good)))["success"] is False
    assert calls == []


def test_legacy_tools_cannot_bypass_read_only_or_allowlist():
    b, calls = boundary(Policy(read_only=True))
    for name, canonical in b.contract["legacy"].items():
        if b.tools[canonical]["annotations"].get("readOnlyHint"):
            continue
        args = sample(b.contract["legacySchemas"][name])
        result = envelope_of(run(b.call_tool(name, args)))
        assert result["success"] is False
        assert result["meta"]["outcome"] == "not_sent"
    assert calls == []
    b, calls = boundary(Policy(allowed_tools=()))
    for name, schema in b.contract["legacySchemas"].items():
        assert envelope_of(run(b.call_tool(name, sample(schema))))["success"] is False
    assert calls == []


def test_wire_failure_sets_is_error_and_keeps_structured_envelope():
    b, _ = boundary(Policy(allowed_tools=()))
    name = next(iter(b.tools))
    args = sample(b.tools[name]["inputSchema"].get("oneOf", [b.tools[name]["inputSchema"]])[0])
    result = run(b.wire_call(name, args))
    assert result.isError is True
    assert result.structuredContent == json.loads(result.content[0].text)
    Draft202012Validator(b.contract["resultSchema"]).validate(result.structuredContent)


def test_sdk_callbacks_use_the_contract():
    server = FastMCP("contract-test")
    b = install_contract(server, Policy())
    assert [t.model_dump(exclude_none=True) for t in run(server.list_tools())] == b.contract[
        "tools"
    ]


def test_factories_snapshot_configuration_without_global_cache(monkeypatch):
    from modbus_mcp.server import create_server

    monkeypatch.setenv("MODBUS_PORT", "1502")
    first = create_server()
    monkeypatch.setenv("MODBUS_PORT", "2502")
    second = create_server()
    assert first.configuration[0].port == 1502
    assert second.configuration[0].port == 2502
    assert first._tool_manager is not second._tool_manager
    assert first.contract_boundary.guard is not second.contract_boundary.guard


def test_only_declared_local_status_tools_use_reserved_capacity():
    b, calls = boundary(Policy(max_in_flight=1))
    call = b.control.admit("busy", "read_register")
    local_names = set(b.contract["localStatusTools"])
    assert local_names <= b.tools.keys()
    for name, tool in b.tools.items():
        args = sample(tool["inputSchema"].get("oneOf", [tool["inputSchema"]])[0])
        result = envelope_of(run(b.call_tool(name, args)))
        assert result["success"] is (name in local_names), name
    b.guard.finish(call, None)


def test_bounded_requests_refuse_before_dispatch_or_audit(monkeypatch):
    b, calls = boundary()
    name = next(n for n, t in b.tools.items() if not t["annotations"].get("readOnlyHint"))
    schema = b.tools[name]["inputSchema"]
    base = sample(schema.get("oneOf", [schema])[0])
    audits = []
    monkeypatch.setattr(b.guard.audit, "record", lambda *args, **kwargs: audits.append(args))
    deep = []
    for _ in range(b.contract["limits"]["maxNestingDepth"] + 1):
        deep = [deep]
    cycle = []
    cycle.append(cycle)
    oversized = [None] * (b.contract["limits"]["maxContainerItems"] + 1)
    broad = [[None] * 10000 for _ in range(6)]
    for payload in [
        deep,
        cycle,
        oversized,
        broad,
        "x" * (b.guard.policy.max_request_bytes + 1),
    ]:
        value = envelope_of(run(b.call_tool(name, {**base, "oversized": payload})))
        assert value["success"] is False
        assert value["meta"]["code"] == "resource_limit"
        assert (value["meta"]["outcome"], value["meta"]["request_sent"]) == ("not_sent", False)
    assert calls == audits == []
    assert b.guard.active == b.guard.controls == 0


@pytest.mark.parametrize(
    "payload", [float("nan"), float("inf"), object(), {1: "invalid key"}, "\ud800"]
)
def test_non_json_arguments_fail_as_envelopes(payload):
    b, calls = boundary()
    name = next(iter(b.tools))
    value = envelope_of(run(b.call_tool(name, {"invalid": payload})))
    assert value["success"] is False
    assert value["meta"]["code"] == "invalid_arguments"
    assert calls == []


def test_unexpected_write_failure_is_uncertain_and_does_not_leak_payload():
    b, calls = boundary()
    name = next(n for n, t in b.tools.items() if not t["annotations"].get("readOnlyHint"))
    schema = b.tools[name]["inputSchema"]
    args = sample(schema.get("oneOf", [schema])[0])

    async def crash(*args):
        raise RuntimeError("private-payload-value")

    b.original_call = crash
    result = run(b.wire_call(name, args))
    assert result.isError is True
    value = result.structuredContent
    assert value["meta"]["outcome"] == "unknown"
    assert value["meta"]["request_sent"] is None
    assert "private-payload-value" not in result.content[0].text
    assert b.guard.active == b.guard.controls == 0


@pytest.mark.parametrize("text_only", [False, True])
def test_audit_result_failure_preserves_outcome_and_text_parity(monkeypatch, text_only):
    b, calls = boundary()
    name = next(n for n, t in b.tools.items() if not t["annotations"].get("readOnlyHint"))
    schema = b.tools[name]["inputSchema"]
    args = sample(schema.get("oneOf", [schema])[0])

    def record(phase, **fields):
        if phase == "result":
            raise OSError("audit unavailable after send")

    async def written(*args):
        b.control.authorize([Effect("1/holding/0", 1)]).use()
        result = as_result(
            {
                "success": True,
                "data": None,
                "error": None,
                "meta": {"outcome": "written", "request_sent": True},
            }
        )

        return result[0] if text_only else result

    b.original_call = written
    monkeypatch.setattr(b.guard.audit, "record", record)
    result = run(b.call_tool(name, args))
    value = envelope_of(result)
    assert json.loads(result[0][0].text) == value
    assert value["success"] is True
    assert value["meta"] == {"outcome": "written", "request_sent": True, "audit_error": True}
    assert b.guard.active == b.guard.controls == 0


def test_cancellation_releases_admission_without_retry():
    async def exercise():
        b, _ = boundary(Policy(max_in_flight=1))
        name = next(n for n, t in b.tools.items() if not t["annotations"].get("readOnlyHint"))
        schema = b.tools[name]["inputSchema"]
        args = sample(schema.get("oneOf", [schema])[0])
        started = asyncio.Event()
        calls = []

        async def wait(*args):
            calls.append(args)
            started.set()
            await asyncio.Event().wait()

        b.original_call = wait
        task = asyncio.create_task(b.call_tool(name, args))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(calls) == 1
        assert b.guard.active == b.guard.controls == 0

    run(exercise())


def test_unknown_arguments_rejected_on_direct_routes_and_legacy_aliases():
    b, calls = boundary()
    for name, schema in b.contract["legacySchemas"].items():
        args = sample(schema)
        args["misspelled_parameter"] = "do not dispatch"
        value = envelope_of(run(b.call_tool(name, args)))
        assert value["success"] is False, name
        assert value["meta"]["code"] == "invalid_arguments", name
    assert calls == []


@pytest.mark.parametrize("failure", ["runtime", "validation"])
def test_native_wrapper_never_calls_post_send_validation_error_not_sent(failure):
    from mcp.types import ToolAnnotations
    from pydantic import BaseModel

    from modbus_mcp.infrastructure.control_context import _CALL
    from modbus_mcp.protocol.server import ModbusMCP

    class Reply(BaseModel):
        count: int

    server = ModbusMCP("post-send-error-test")
    sends = []

    @server.tool(annotations=ToolAnnotations(destructiveHint=True, readOnlyHint=False))
    async def mask_write_register(address: int, and_mask: int, or_mask: int) -> dict:
        sends.append(True)
        _CALL.get().frames += 1
        if failure == "validation":
            Reply.model_validate({"count": "invalid"})
        raise RuntimeError("private-device-result")

    b = install_contract(server, Policy())
    refused = run(b.wire_call("mask_write_register", {"address": {}, "and_mask": 2, "or_mask": 3}))
    assert refused.structuredContent["meta"]["outcome"] == "not_sent"
    assert sends == []
    result = run(b.wire_call("mask_write_register", {"address": 1, "and_mask": 2, "or_mask": 3}))
    assert result.isError is True
    assert result.structuredContent["meta"]["outcome"] == "unknown"
    assert result.structuredContent["meta"]["request_sent"] is True
    assert len(sends) == 1
    assert b.guard.active == b.guard.controls == 0


def test_oversized_requests_are_not_copied_before_limit_check():
    class NoCopyDict(dict):
        def items(self):
            raise AssertionError("routing copied oversized arguments")

    b, calls = boundary()
    name, route = next((n, r) for n, r in b.contract["routes"].items() if "selector" in r)
    arguments = NoCopyDict(
        {str(i): None for i in range(b.contract["limits"]["maxContainerItems"] + 1)}
    )
    arguments[route["selector"]] = next(iter(route["options"]))
    result = envelope_of(run(b.call_tool(name, arguments)))
    assert result["meta"]["code"] == "resource_limit"
    assert calls == []
