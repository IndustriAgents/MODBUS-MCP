"""Policy targets resolve to registers, and writes to the values they leave there."""

from __future__ import annotations

from decimal import Decimal

import pytest
from industriconnect_core import UNKNOWN, Guard, Policy, Refusal

from modbus_mcp import codec
from modbus_mcp.config import ConfigError, parse_tag_map
from modbus_mcp.domain.targets import WriteTargets

TAGS = parse_tag_map(
    {
        "valve": {"address": 0},
        "level": {"table": "input", "address": 0},
        "pair": {"address": 10, "count": 2, "dtype": "uint32", "wordorder": "little"},
        "other_unit": {"address": 0, "slave_id": 7},
        "pump": {"table": "coil", "address": 0},
    }
)
FLOAT = {"unit": 1, "table": "holding", "address": 40, "dtype": "float32"}


def compiled(*rules, unit=1):
    policy = Policy.from_dict(
        {"version": 2, "read_only": False, "control": {"targets": list(rules)}}
    )
    targets = WriteTargets(TAGS, unit)
    return targets, Guard(policy, "modbus", resolver=targets)


def at(address, table="holding", unit=1, **fields):
    return {"unit": unit, "table": table, "address": address, **fields}


def decision(guard, effects):
    for effect in effects:
        rule = guard.rules.rule_for(effect.target)
        if rule is None:
            return "target_not_allowed"
        try:
            rule.check(effect)
        except Refusal as refusal:
            return refusal.reason
    return "allowed"


def test_every_value_of_a_tag_has_the_limit_and_is_decoded_with_its_order():
    targets, guard = compiled({"target": {"tag": "pair"}, "max": 70000})
    words = codec.encode([70000, 70001], "uint32", "big", "little")
    effects = targets.registers(1, 10, words)
    assert [(e.target, e.value, e.label) for e in effects] == [
        ("1/holding/10", 70000, "pair[0]"),
        ("1/holding/12", 70001, "pair[1]"),
    ]
    assert decision(guard, effects[:1]) == "allowed"
    assert decision(guard, effects[1:]) == "value_above_max"


@pytest.mark.parametrize(("address", "count"), [(40, 1), (41, 1), (39, 2), (41, 2)])
def test_writing_part_of_a_value_is_unverifiable(address, count):
    targets, guard = compiled(
        {"target": FLOAT, "min": 0}, {"target": at(39), "min": 0}, {"target": at(42), "min": 0}
    )
    effects = targets.registers(1, address, [0] * count)
    assert UNKNOWN in [effect.value for effect in effects]
    assert decision(guard, effects) == "value_unverifiable"


def test_float_limits_have_the_precision_of_the_register():
    targets, guard = compiled({"target": FLOAT, "min": -0.1, "max": 0.1})

    def write(value):
        return decision(guard, targets.registers(1, 40, codec.encode([value], "float32")))

    assert write(0.1) == write(-0.1) == "allowed"
    assert write(0.10000001) == "value_above_max"
    assert decision(guard, targets.registers(1, 40, [0x7FC0, 0])) == "value_unverifiable"  # NaN
    assert decision(guard, targets.registers(1, 40, [0x7F80, 0])) == "value_unverifiable"  # inf


def test_scaled_float_limit_takes_the_route_of_a_written_value():
    scaled = {**FLOAT, "scale": 0.1, "offset": 5}
    targets, guard = compiled({"target": scaled, "max": 7.3})
    raw = codec.encode([float((Decimal("7.3") - 5) / Decimal("0.1"))], "float32")
    assert decision(guard, targets.registers(1, 40, raw)) == "allowed"


def test_a_64_bit_value_is_compared_exactly():
    wide = at(0, dtype="uint64")
    targets, guard = compiled({"target": wide, "max": 2**63})
    assert decision(guard, targets.registers(1, 0, codec.encode([2**63], "uint64"))) == "allowed"
    over = codec.encode([2**63 + 1], "uint64")
    assert decision(guard, targets.registers(1, 0, over)) == "value_above_max"


def test_rules_are_per_unit_and_broadcast_is_never_implied():
    targets, guard = compiled({"target": {"tag": "valve"}, "max": 100})
    for unit, expected in [(1, "allowed"), (2, "target_not_allowed"), (0, "target_not_allowed")]:
        assert decision(guard, targets.registers(unit, 0, [1])) == expected
    with pytest.raises(ConfigError, match="broadcast"):
        compiled({"target": {"tag": "valve"}, "max": 1}, unit=0)
    compiled({"target": {"tag": "other_unit"}, "max": 1}, unit=0)
    targets, guard = compiled({"target": at(0, unit=0), "max": 100})
    assert decision(guard, targets.registers(0, 0, [1])) == "allowed"


def test_a_mask_write_needs_any_value():
    targets, guard = compiled(
        {"target": {"tag": "valve"}, "max": 65535}, {"target": at(5), "any_value": True}
    )
    assert decision(guard, targets.masked_register(1, 0)) == "value_unverifiable"
    assert decision(guard, targets.masked_register(1, 5)) == "allowed"
    assert decision(guard, targets.masked_register(1, 6)) == "target_not_allowed"


def test_coils_and_registers_at_one_address_are_different_targets():
    targets, guard = compiled({"target": {"tag": "pump"}, "enum": [True]})
    assert decision(guard, targets.coils(1, 0, [True])) == "allowed"
    assert decision(guard, targets.coils(1, 0, [False])) == "value_not_in_enum"
    assert decision(guard, targets.coils(1, 0, [True, True])) == "target_not_allowed"
    assert decision(guard, targets.registers(1, 0, [1])) == "target_not_allowed"


@pytest.mark.parametrize(
    ("rules", "message"),
    [
        ([{"target": {"tag": "missing"}, "max": 1}], "unknown tag"),
        ([{"target": {"tag": ["valve"]}, "max": 1}], "unknown tag"),
        ([{"target": {"tag": "level"}, "max": 1}], "read-only"),
        ([{"target": {"tag": "valve", "unit": 1}, "max": 1}], "no other field"),
        ([{"target": {"table": "holding", "address": 1}, "max": 1}], "unit is required"),
        ([{"target": at(1, unit=None), "max": 1}], "unit is required"),
        ([{"target": at(1, unit=256), "max": 1}], "slave_id"),
        ([{"target": at(1, unit=True), "max": 1}], "slave_id"),
        ([{"target": at(1, table="input"), "max": 1}], "table must be"),
        ([{"target": at(1, colour="red"), "max": 1}], "unknown field"),
        ([{"target": at(65535, dtype="uint32"), "max": 1}], "past 65535"),
        ([{"target": at(1, dtype="uint24"), "max": 1}], "Unsupported dtype"),
        ([{"target": at(1.5), "max": 1}], "address must be an integer"),
        ([{"target": {"tag": "pump"}, "max": 1}], "coil"),
        ([{"target": {"tag": "pump"}, "enum": [1]}], "true or false"),
        ([{"target": {"tag": "valve"}, "enum": [True]}], "numbers"),
        ([{"target": FLOAT, "max": 1e39}], "does not fit"),
        ([{"target": {"tag": "valve"}, "max": 1}, {"target": at(0), "max": 2}], "overlaps"),
        ([{"target": FLOAT, "max": 1}, {"target": at(41), "max": 2}], "overlaps"),
    ],
)
def test_a_wrong_target_stops_startup_and_names_the_rule(rules, message):
    with pytest.raises(ValueError, match=message) as caught:
        compiled(*rules)
    assert "control.targets[" in str(caught.value)
