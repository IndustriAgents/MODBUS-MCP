"""Policy for one server instance: admission of calls and authorization of writes."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping, Sequence

from industriconnect_core import Call, Effect, Guard, Permit, PermitError, Policy

from ..config import Settings, Tag
from ..domain.operations import OPERATION_CLASSES
from ..domain.targets import WriteTargets
from ..infrastructure.control_context import _ADMITTED


class WriteControl:
    def __init__(self, policy: Policy, settings: Settings, tags: Mapping[str, Tag]):
        self.targets = WriteTargets(tags, settings.default_slave_id)
        self.guard = Guard(policy, "modbus", resolver=self.targets, endpoint=settings.target)

    def admit(self, tool: str, operation: str, *, local: bool = False) -> Call:
        return self.guard.admit(
            tool=tool,
            operation=operation,
            operation_class=OPERATION_CLASSES.get(operation),
            local=local,
        )

    @contextlib.contextmanager
    def running(self, call: Call) -> Iterator[None]:
        """Make `call` the one that writes in this context are authorized under."""
        token = _ADMITTED.set(call)
        try:
            yield
        finally:
            _ADMITTED.reset(token)

    def authorize(self, effects: Sequence[Effect]) -> Permit:
        call = _ADMITTED.get()
        if call is None:
            raise PermitError("A write was attempted outside an admitted tool call")
        return self.guard.authorize(call, effects)
