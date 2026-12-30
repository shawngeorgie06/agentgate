"""The services agents can use, and what each permission allows.

Permissions, temporary grants, approvals and iMessage all read this table, so a
new connector is described once.

The main account of a service keeps plain names such as ``gmail:read``. An account the owner adds
has its own name in them, ``gmail.work:read``, so a rule for one account never covers another.
"""
from __future__ import annotations

import re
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
MAIN = 'main'  # how agents and the app name the account that has no name of its own
_ACCOUNT = r'[a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?'
_NAMED = re.compile(rf'({"|".join(SERVICES)})\.({_ACCOUNT}):([a-z]+)')


def valid_account(name: object) -> bool:
    return isinstance(name, str) and name != MAIN and re.fullmatch(_ACCOUNT, name) is not None


def base_and_account(resource: str) -> tuple[str, str]:
    """('gmail:read', 'work') for 'gmail.work:read'. Any other name comes back unchanged, without an account."""
    match = _NAMED.fullmatch(resource)
    if match is None or match[2] == MAIN or f'{match[1]}:{match[3]}' not in RESOURCES:
        return resource, ''
    return f'{match[1]}:{match[3]}', match[2]


def for_account(resource: str, account: str) -> str:
    """The name of a service's permission for one account. Names that belong to no service stay as they are."""
    if not account or resource not in RESOURCES:
        return resource
    service, _, operation = resource.partition(':')
    return f'{service}.{account}:{operation}'


def is_resource(name: str) -> bool:
    return base_and_account(name)[0] in RESOURCES


def is_write(name: str) -> bool:
    return base_and_account(name)[0] in WRITE_RESOURCES


def account_label(service: str, account: str) -> str:
    return SERVICES[service].label + (f' ({account})' if account else '')


def reserved_for_actions(name: str) -> bool:
    """Names that approvals describe as an action, so no stored key may be asked for by one.

    Otherwise "Approve send" could hand over a key that happens to be named gmail:send.
    """
    return is_resource(name) or name.startswith(POLICY_PREFIX)


def choices(resource: str) -> tuple[str, ...]:
    """Permissions an operator may grant for a resource, besides denying it."""
    return ('ask',) if is_write(resource) else ('allow', 'ask')
