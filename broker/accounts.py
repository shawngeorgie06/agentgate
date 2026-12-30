"""The accounts connected for each service: a main one, and any the owner adds under a name of their own.

Each account has its own sign-in, permissions, provider and record of what was already sent. The main account
keeps the names it had before others could be added, so nothing changes for it.
"""
from __future__ import annotations

import json
import threading
import uuid

from broker.integrations.gmail import INTERNAL_PREFIX
from broker.integrations.sign_in import saved_as
from broker.services import MAIN, SERVICES, account_label, valid_account

NAMES = INTERNAL_PREFIX + 'accounts'
MOST_ADDED = 5  # for each service


class AccountError(ValueError):
    """A fixed message for the owner."""


def _saved_names(store) -> list[tuple[str, str]]:
    try:
        saved = json.loads(store.retrieve(NAMES))
    except KeyError:
        saved = []
    except (ValueError, TypeError):
        saved = None
    # The entry is sealed, so this means a newer version wrote it. Dropping names would orphan their sign-ins.
    if not isinstance(saved, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and pair[0] in SERVICES and valid_account(pair[1]) for pair in saved):
        raise ValueError('The saved list of accounts is not readable by this version of AgentGate.')
    return [(service, name) for service, name in saved]


def _saved_address(store, account_name: str) -> str | None:
    try:
        saved = json.loads(store.retrieve(account_name))
    except (KeyError, ValueError, TypeError):
        return None
    found = (saved.get('email') or saved.get('login')) if isinstance(saved, dict) else None
    return found if isinstance(found, str) and found else None


def clash(store, service: str, token_name: str, account_name: str, address: str, *, account: str) -> str | None:
    """Why a Google sign-in for ``address`` must not be saved for ``account``, or None. Takes the main account's saved names.

    The same mailbox under two names would let a draft go out twice, and an agent that may not
    use it under one name could use it under the other.
    """
    stored = store.list_names()
    for name in ['', *(added for saved_service, added in _saved_names(store) if saved_service == service)]:
        if name == account or saved_as(token_name, name) not in stored:
            continue
        label = account_label(service, name) if name else f'the main {SERVICES[service].label} account'
        known = _saved_address(store, saved_as(account_name, name))
        if known is None:  # a sign-in made with an older version, not looked at since
            return f'AgentGate does not know yet which address {label} uses. Press Refresh under Connections, then try again.'
        if known.casefold() == address.casefold():
            return f'You signed in to the account that {label} already uses. Choose another one.'
    return None


class Accounts:
    def __init__(self, broker, tools: dict):
        """``tools`` holds the main account's tools for each service."""
        self.broker = broker
        # Held while a new sign-in is compared with the others and saved, so two cannot save the same account at once.
        self.lock = threading.RLock()
        self._tools = {(service, ''): made for service, made in tools.items()}
        self._ids: dict[tuple[str, str], str] = {}
        for service, name in _saved_names(broker.store):
            self._publish(service, name, self._made(service, name))

    def _made(self, service: str, name: str):
        main = self._tools[(service, '')]
        return type(main)(self.broker, type(main.provider)(self.broker.store, account=name))

    def _publish(self, service: str, name: str, made) -> None:
        self._ids[(service, name)] = uuid.uuid4().hex  # first: once the account can be found, an older page must not match it
        self._tools = {**self._tools, (service, name): made}

    def identity(self, service: str, name: str) -> str:
        """Differs once a name is removed and added again, so that a page opened before cannot change the new account."""
        return self._ids[(service, name)] if name else ''

    def added(self) -> list[tuple[str, str]]:
        return [(service, name) for service, name in self._tools if name]

    def exists(self, service: object, name: object) -> bool:
        return isinstance(service, str) and isinstance(name, str) and (service, name) in self._tools

    def tools(self, service: str, name: str):
        """The tools for one account, or None when there is no such account."""
        return self._tools.get((service, '' if name == MAIN else name))

    def connected(self, service: str, name: str) -> bool:
        """Whether a sign-in is saved and was not refused. Asks no service."""
        return self._works(self._tools.get((service, name)))

    def _works(self, tools) -> bool:
        if tools is None:  # removed meanwhile
            return False
        provider = tools.provider
        return (not provider._suspended and not provider.refused
                and (provider.token_name in self.broker.store.list_names() or getattr(provider, '_factory', None) is not None))

    def address(self, service: str, name: str) -> str | None:
        """The email address or GitHub login saved for an account."""
        tools = self._tools.get((service, name))
        return _saved_address(self.broker.store, tools.provider.account_name) if tools is not None else None

    def check_new(self, service: object, name: object) -> None:
        """Raise unless an account can be added under this name."""
        if service not in SERVICES:
            raise AccountError('Choose a supported service.')
        if not valid_account(name):
            raise AccountError(f'Use 1 to 30 lowercase letters, numbers or hyphens for the name, and not "{MAIN}".')
        if self.exists(service, name):
            raise AccountError('There is already an account with this name.')
        if sum(added == service for added, _ in self.added()) >= MOST_ADDED:
            raise AccountError(f'You can add up to {MOST_ADDED} accounts to a service.')

    def add(self, service: str, name: str) -> None:
        with self.lock:
            self.check_new(service, name)
            made = self._made(service, name)  # before the name is saved: one that cannot be opened would stop the next start
            self._save([*self.added(), (service, name)])
            self._publish(service, name, made)

    def remove(self, service: str, name: str) -> None:
        """Forget an added account and its sign-in. What it already sent stays on record, in case the name is used again."""
        with self.lock:
            if not name or not self.exists(service, name):
                raise AccountError('That account no longer exists.')
            provider = self._tools[(service, name)].provider
            self._save([pair for pair in self.added() if pair != (service, name)],
                       delete=(provider.token_name, provider.account_name))
            self._tools = {pair: made for pair, made in self._tools.items() if pair != (service, name)}

    def _save(self, pairs, delete=()):
        stored = self.broker.store.list_names()
        self.broker.store.update({NAMES: json.dumps(pairs)}, delete=tuple(name for name in delete if name in stored))

    def for_agent(self, agent: str) -> list[dict]:
        """The accounts an agent may use or ask to use. Addresses are left out: an agent learns those by reading."""
        now = self._tools  # an account may be removed meanwhile
        return [{'service': service, 'account': name or MAIN, 'connected': self._works(now[(service, name)])}
                for service, name in sorted(now)
                if not all(now[(service, name)].access.hard_denied(agent, resource)
                           for resource in SERVICES[service].resources)]
