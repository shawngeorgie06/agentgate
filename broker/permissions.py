"""Operator-managed service permissions with atomic storage and conflict detection."""
from __future__ import annotations

import hashlib
from pathlib import Path

from broker.policy_engine import PolicyEngine, PolicyError, load_policies, replace_policies
from broker.services import SERVICES, account_label, base_and_account, choices, for_account, is_write

MARKER = 'agentgate-permissions'


class PermissionConflict(ValueError):
    pass


class Permissions:
    def __init__(self, broker):
        self.broker = broker
        self.path = Path(broker.config.policies_path)

    def _snapshot(self):
        try:
            raw, doc = load_policies(self.path)
        except PolicyError:
            raise PolicyError('The policy file is invalid. Repair it before editing permissions.') from None
        return raw, doc

    def _agent(self, agent_id):
        registry = self.broker.agent_registry
        if registry is None:
            raise ValueError('Agent identities are unavailable.')
        agent = next((row for row in registry.list_agents() if row['id'] == agent_id), None)
        if agent is None:
            raise ValueError('Choose a registered agent.')
        return agent

    @staticmethod
    def _service(service):
        if service not in SERVICES:
            raise ValueError('Choose a supported service.')
        return service

    def _resources(self, service, account):
        self._service(service)
        if account and not self.broker.accounts.exists(service, account):
            raise ValueError('That account no longer exists. Reload and choose another.')
        return tuple(for_account(resource, account) for resource in SERVICES[service].resources)

    def _revision(self, raw, service, account):
        identity = self.broker.accounts.identity(service, account) if account else ''
        return hashlib.sha256(raw + identity.encode()).hexdigest()

    @staticmethod
    def _time_windows(doc, agent_id, resources):
        windows = []
        for rule in doc['policies']:
            if rule.get('agent') not in (agent_id, '*') or not rule.get('time_window'):
                continue
            for resource in resources:
                if rule.get('credential') in (resource, '*'):
                    windows.append({'resource': resource, 'policy': rule['name'], 'start': rule['time_window']['start'], 'end': rule['time_window']['end']})
        return windows

    def view(self, agent_id, service='gmail', account=''):
        resources = self._resources(service, account)
        agent = self._agent(agent_id)
        raw, doc = self._snapshot()
        engine = PolicyEngine(doc['policies'])
        permissions = {}
        for resource in resources:
            decision = engine.evaluate(agent_id, resource)
            write = is_write(resource)
            permissions[resource] = ('ask' if write else 'allow') if decision.auto_approve else ('ask' if decision.escalate else 'deny')
        return {'agent': agent, 'connection': service, 'permissions': permissions, 'revision': self._revision(raw, service, account),
                'time_windows': self._time_windows(doc, agent_id, resources)}

    def save(self, agent_id, permissions, revision, *, service='gmail', account='', acknowledge_time_windows=False):
        resources = self._resources(service, account)
        agent = self._agent(agent_id)
        if agent['status'] != 'active':
            raise ValueError('Only active agents can have their permissions changed.')
        if not isinstance(permissions, dict) or set(permissions) != set(resources):
            raise ValueError(f'Choose access for all {len(resources)} {account_label(service, account)} operations.')
        for resource, value in permissions.items():
            if not isinstance(value, str) or value not in (*choices(resource), 'deny'):
                message = 'Sending must require approval or be denied.' if base_and_account(resource)[0] == 'gmail:send' else 'Write operations must require approval or be denied.'
                raise ValueError('Invalid permission selection. ' + message)
        raw, doc = self._snapshot()
        if not isinstance(revision, str) or revision != self._revision(raw, service, account):
            raise PermissionConflict('Permissions changed elsewhere. Reload and review before saving.')
        if self._time_windows(doc, agent_id, resources) and acknowledge_time_windows is not True:
            raise ValueError('Explicitly acknowledge replacing existing time windows with all-time rules.')
        # Gmail rules were saved before other services existed, so their marker has no suffix.
        marker = self._marker(service, account)
        managed = [{'name': f'{marker}:{agent_id}:{resource}', 'managed_by': marker,
                    'agent': agent_id, 'credential': resource,
                    'auto_approve': value == 'allow', 'escalate': value == 'ask'}
                   for resource, value in permissions.items()]
        retained = [rule for rule in doc['policies'] if not (rule.get('managed_by') == marker and rule.get('agent') == agent_id)]
        doc['policies'] = managed + retained
        engine = replace_policies(self.path, raw, doc)
        if engine is None:
            raise PermissionConflict('Permissions changed elsewhere. Reload and review before saving.')
        self.broker.engine = engine
        self.broker.invalidate_agent_requests()
        return self.view(agent_id, service, account)

    @staticmethod
    def _marker(service, account):
        if account:
            return f'{MARKER}:{service}.{account}'
        return MARKER if service == 'gmail' else f'{MARKER}:{service}'

    def forget(self, service, account):
        """Drop every rule for one added account, so that a later account with its name starts without them."""
        raw, doc = self._snapshot()
        gone = {for_account(resource, account) for resource in SERVICES[service].resources}
        kept = [rule for rule in doc['policies'] if rule['credential'] not in gone]
        if len(kept) == len(doc['policies']):
            return
        engine = replace_policies(self.path, raw, {**doc, 'policies': kept})
        if engine is None:
            raise PermissionConflict('Permissions changed elsewhere. Reload and try again.')
        self.broker.engine = engine
        self.broker.invalidate_agent_requests()
