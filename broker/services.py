"""The services agents can use, and what each permission allows.

Permissions, temporary grants, approvals and iMessage all read this table, so a
new connector is described once.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Service:
    id: str
    label: str
    resources: tuple[str, ...]
    writes: frozenset[str]  # always need the operator's approval


def _service(service_id: str, label: str, *, open_operations: tuple[str, ...], writes: tuple[str, ...]) -> Service:
    def names(operations):
        return tuple(f'{service_id}:{operation}' for operation in operations)
    return Service(service_id, label, names(open_operations + writes), frozenset(names(writes)))


SERVICES = {service.id: service for service in (
    _service('gmail', 'Gmail', open_operations=('read', 'draft'), writes=('send',)),
    _service('github', 'GitHub', open_operations=('read',), writes=('write',)),
    _service('calendar', 'Google Calendar', open_operations=('read',), writes=('write',)),
)}
RESOURCES = frozenset(resource for service in SERVICES.values() for resource in service.resources)
WRITE_RESOURCES = frozenset(resource for service in SERVICES.values() for resource in service.writes)
POLICY_PREFIX = 'policy.add:'
READ_LABELS = {f'{service.id}:read': service.label for service in SERVICES.values()}


def reserved_for_actions(name: str) -> bool:
    """Names that approvals describe as an action, so no stored key may be asked for by one.

    Otherwise "Approve send" could hand over a key that happens to be named gmail:send.
    """
    return name in RESOURCES or name.startswith(POLICY_PREFIX)


def choices(resource: str) -> tuple[str, ...]:
    """Permissions an operator may grant for a resource, besides denying it."""
    return ('ask',) if resource in WRITE_RESOURCES else ('allow', 'ask')
