"""What a write changes, and which policy rule covers it.

Rules are matched by address, not by the tool used, so a raw register write to a
tag's registers meets the tag's limits. Values are decoded back from the registers
about to be sent.
"""

from __future__ import annotations

import decimal
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from industriconnect_core import UNKNOWN, Effect, ExactTargets, TargetRule

from .. import codec
from ..config import ConfigError, Tag, parse_tag
from .model import _decimal

_ADDRESS_FIELDS = {
    "unit",
    "table",
    "address",
    "count",
    "dtype",
    "byteorder",
    "wordorder",
    "scale",
    "offset",
}
_FLOATS = ("float32", "float64")
# Enough digits to hold any float64 exactly, scaled.
_EXACT = decimal.Context(prec=2000)


def _key(unit: int, table: str, address: int) -> str:
    return f"{unit}/{table}/{address}"


@dataclass(frozen=True)
class _Element:
    """One value of a target: the registers or the coil that hold it."""

    tag: Tag
    unit: int
    start: int
    label: str

    @property
    def size(self) -> int:
        return 1 if self.tag.table == "coil" else codec.register_count(self.dtype)

    @property
    def dtype(self) -> str:
        return self.tag.dtype or "uint16"

    @property
    def key(self) -> str:
        return _key(self.unit, self.tag.table, self.start)

    def decode(self, registers: Sequence[int]) -> Decimal:
        (raw,) = codec.decode(registers, self.dtype, 1, self.tag.byteorder, self.tag.wordorder)
        value = Decimal(raw)
        if not value.is_finite() or (self.tag.scale == 1 and self.tag.offset == 0):
            return value
        scaled = _EXACT.multiply(value, _decimal(self.tag.scale))
        return _EXACT.add(scaled, _decimal(self.tag.offset))

    def stored(self, limit: Decimal) -> Decimal:
        """A limit as this float type holds it, by the route a written value takes."""
        with decimal.localcontext() as context:
            context.prec = 120  # as _unscale does for a written value
            raw = (limit - _decimal(self.tag.offset)) / _decimal(self.tag.scale)
        return self.decode(
            codec.encode([float(raw)], self.dtype, self.tag.byteorder, self.tag.wordorder)
        )


class WriteTargets:
    """Resolves the targets of a policy against the tag map."""

    def __init__(self, tags: Mapping[str, Tag], default_unit: int):
        self._tags = tags
        self._default_unit = default_unit
        self._covered: dict[tuple[int, str, int], _Element] = {}

    def compile(self, targets: Sequence[TargetRule]) -> ExactTargets:
        pairs = []
        owners: dict[tuple[int, str, int], TargetRule] = {}
        for rule in targets:
            for element in self._elements(rule):
                for address in range(element.start, element.start + element.size):
                    place = (element.unit, element.tag.table, address)
                    if place in owners:
                        raise ConfigError(
                            f"{rule.where} overlaps {owners[place].where} at {_key(*place)}"
                        )
                    owners[place] = rule
                    self._covered[place] = element
                pairs.append((element.key, self._fit(rule, element)))
        return ExactTargets(pairs)

    def registers(self, unit: int, address: int, values: Sequence[int]) -> list[Effect]:
        """The effects of writing these 16-bit words to holding registers."""
        effects: dict[str, Effect] = {}
        for offset, word in enumerate(values):
            element = self._covered.get((unit, "holding", address + offset))
            if element is None:
                key = _key(unit, "holding", address + offset)
                effects[key] = Effect(key, word)
            elif element.key not in effects:
                first = element.start - address
                if first >= 0 and first + element.size <= len(values):
                    value = element.decode(values[first : first + element.size])
                else:
                    # Only part of the value is written; the rest is whatever is there.
                    value = UNKNOWN
                effects[element.key] = Effect(element.key, value, element.label)
        return list(effects.values())

    def masked_register(self, unit: int, address: int) -> list[Effect]:
        """The result of a mask write depends on what the register holds now."""
        element = self._covered.get((unit, "holding", address))
        if element is None:
            return [Effect(_key(unit, "holding", address), UNKNOWN)]
        return [Effect(element.key, UNKNOWN, element.label)]

    def coils(self, unit: int, address: int, values: Sequence[bool]) -> list[Effect]:
        effects = []
        for offset, value in enumerate(values):
            element = self._covered.get((unit, "coil", address + offset))
            label = element.label if element else None
            effects.append(Effect(_key(unit, "coil", address + offset), value, label))
        return effects

    def _elements(self, rule: TargetRule) -> Iterator[_Element]:
        tag, unit = self._resolve(rule)
        size = 1 if tag.table == "coil" else codec.register_count(tag.dtype or "uint16")
        for index in range(tag.count):
            label = tag.name if tag.count == 1 else f"{tag.name}[{index}]"
            yield _Element(tag, unit, tag.address + index * size, label)

    def _resolve(self, rule: TargetRule) -> tuple[Tag, int]:
        target = rule.target
        if "tag" in target:
            name = target["tag"]
            if set(target) != {"tag"}:
                raise ConfigError(f"{rule.where}.target: a tag target takes no other field")
            tag = self._tags.get(name) if isinstance(name, str) else None
            if tag is None:
                raise ConfigError(f"{rule.where}.target: unknown tag {name!r}")
            if not tag.writable:
                raise ConfigError(f"{rule.where}.target: tag {name!r} is read-only ({tag.table})")
            if tag.slave_id is None and self._default_unit == 0:
                raise ConfigError(
                    f"{rule.where}.target: tag {name!r} would use unit 0, which is broadcast; "
                    "set slave_id on the tag if that is intended"
                )
            return tag, self._default_unit if tag.slave_id is None else tag.slave_id
        unknown = set(target) - _ADDRESS_FIELDS
        if unknown:
            raise ConfigError(f"{rule.where}.target: unknown field(s) {', '.join(sorted(unknown))}")
        for name in ("unit", "table", "address"):
            if name not in target:
                raise ConfigError(f"{rule.where}.target: {name} is required")
        # The tag map has the same fields, except that its "unit" is a label such as "bar".
        spec: dict[str, Any] = {
            name: float(value) if isinstance(value, Decimal) else value
            for name, value in target.items()
            if name != "unit"
        }
        unit = target["unit"]
        if unit is None:
            raise ConfigError(f"{rule.where}.target: unit is required")
        if spec["table"] not in ("holding", "coil"):
            raise ConfigError(f"{rule.where}.target: table must be 'holding' or 'coil'")
        if spec["table"] == "holding":
            spec.setdefault("dtype", "uint16")
        try:
            tag = parse_tag("target", {**spec, "slave_id": unit})
        except ConfigError as exc:
            raise ConfigError(f"{rule.where}: {exc}") from None
        return replace(tag, name=_key(unit, tag.table, tag.address)), unit

    @staticmethod
    def _fit(rule: TargetRule, element: _Element) -> TargetRule:
        choices = rule.enum or ()
        if element.tag.table == "coil":
            if rule.min is not None or rule.max is not None:
                raise ConfigError(f"{rule.where}: a coil takes enum or any_value, not min or max")
            if not all(isinstance(choice, bool) for choice in choices):
                raise ConfigError(f"{rule.where}.enum must hold true or false for a coil")
            return rule
        if any(isinstance(choice, (bool, str)) for choice in choices):
            raise ConfigError(f"{rule.where}.enum must hold numbers for a register")
        return rule.through(element.stored) if element.dtype in _FLOATS else rule
