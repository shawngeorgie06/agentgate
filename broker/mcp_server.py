from __future__ import annotations

import asyncio
import collections
import datetime
import os
import json
import re

import yaml
from fastmcp import FastMCP

from broker import state
from broker.approval import ApprovalQueue, ApprovalQueueFull, issue_token
from broker.audit import AuditLogger
from broker.config import Config
from broker.credential_store import CredentialStore
from broker.integrations.api_proxy import ApiLinks, KeyWithheld
from broker.integrations.gmail import INTERNAL_PREFIX
from broker.gmail_tools import register_gmail_tools
from broker.policy_engine import PolicyEngine, PolicyError, load_policies, place_policy, replace_policies
from broker.services import POLICY_PREFIX, reserved_for_actions
from fastmcp.server.dependencies import get_access_token


MAX_CREDENTIAL_NAME = 256
USE_API_REQUEST = "This key's value is not released. Use api.request to call its API."
KEYS_WITHHELD = "AgentGate is set never to release API keys. The operator can link this key to its API so that api.request can use it."
RESERVED_NAME = "This name belongs to an AgentGate action, not a stored key. Use that action's own tool. If a key was stored under this name, the operator can store it under another one."
TOO_MANY_PENDING = "This agent has too many requests waiting for approval. Wait for the operator to answer them."


class Broker:
    def __init__(
        self,
        *,
        config: Config,
        store: CredentialStore,
        engine: PolicyEngine,
        audit: AuditLogger,
        approvals: ApprovalQueue,
    ) -> None:
        self.config = config
        self.store = store
        self.api_links = ApiLinks(store)  # keys that agents may use but never receive
        self.engine = engine
        self.audit = audit
        self.approvals = approvals
        self.agent_registry = None
        self.bootstrap_credential = None  # (agent, path) enrolled from --token-file
        self.temporary_grants = None
        self.held = None  # set by build_mcp
        self.builder = None  # does the jobs that the owner texts; only with the app
        self.accounts = None  # set by build_mcp, once the main account's tools exist
        self.policy_revision = 0
        self.passed = collections.deque(maxlen=20)  # latest uses that needed no approval, for the app's map
        self.total_requests = 0
        self.escalated_requests = 0
        self.start_time = datetime.datetime.now()

    def invalidate_agent_requests(self) -> None:
        self.policy_revision += 1
        self.approvals.reject_agent_requests()

    def set_mode(self, mode: str) -> str:
        """Operator change of approval mode: persisted, audited, and applied to waiting agent requests."""
        state.write_mode(self.config.state_path, mode, updated_by="operator")
        self.invalidate_agent_requests()
        self.audit.log_applied(agent="operator", credential_requested=f"mode:{mode}", policy_matched="operator-settings",
                               decision="completed", mode=mode, token_expiry=None)
        return mode

    def toggle_mode(self) -> str:
        return self.set_mode("manual" if state.read_mode(self.config.state_path) == "auto" else "auto")

    def _deny_inactive_identity(self, agent: str, credential: str) -> dict:
        self.audit.log(
            agent=agent, credential_requested=credential, policy_matched="identity-check",
            decision="denied", mode=state.read_mode(self.config.state_path), token_expiry=None,
        )
        return {"granted": False, "token": None, "token_expiry": None,
                "value": None, "reason": "Agent identity is no longer active."}

    async def request_credential(self, agent: str, credential: str, *, identity_guard=None) -> dict:
        if identity_guard is not None and not identity_guard():
            return self._deny_inactive_identity(agent, credential)
        self.total_requests += 1
        mode = state.read_mode(self.config.state_path)

        # Names are shown to the operator and logged, so refuse hidden characters and floods of text.
        if not 0 < len(credential) <= MAX_CREDENTIAL_NAME or not credential.isprintable():
            self.audit.log(
                agent=agent, credential_requested="invalid-name", policy_matched="name-check",
                decision="denied", mode=mode, token_expiry=None,
            )
            return {"granted": False, "token": None, "token_expiry": None,
                    "value": None, "reason": "Credential name is not valid."}

        if credential.startswith(INTERNAL_PREFIX):
            self.audit.log(
                agent=agent, credential_requested=credential, policy_matched="internal-only",
                decision="denied", mode=mode, token_expiry=None,
            )
            return {"granted": False, "token": None, "token_expiry": None,
                    "value": None, "reason": "Integration credentials are broker-only."}

        if reserved_for_actions(credential):
            self.audit.log(
                agent=agent, credential_requested=credential, policy_matched="reserved-name",
                decision="denied", mode=mode, token_expiry=None,
            )
            return {"granted": False, "token": None, "token_expiry": None,
                    "value": None, "reason": RESERVED_NAME}

        if self._withheld(credential):
            return self._deny_withheld(agent, credential, mode)

        if mode == "manual":
            return await self._escalate(agent, credential, mode, policy_name="manual-mode", identity_guard=identity_guard)

        decision = self.engine.evaluate(agent, credential)
        if decision.auto_approve:
            if identity_guard is not None and not identity_guard():
                return self._deny_inactive_identity(agent, credential)
            return self._grant(agent, credential, mode, decision.policy_name)
        return await self._escalate(agent, credential, mode, decision.policy_name, identity_guard=identity_guard)

    def _withheld(self, credential: str) -> bool:
        return credential in self.api_links or self.api_links.withhold_all

    def _deny_withheld(self, agent: str, credential: str, mode: str) -> dict:
        linked = credential in self.api_links
        self.audit.log(
            agent=agent, credential_requested=credential,
            policy_matched="api-request-only" if linked else "keys-withheld",
            decision="denied", mode=mode, token_expiry=None,
        )
        return {"granted": False, "token": None, "token_expiry": None, "value": None,
                "reason": USE_API_REQUEST if linked else KEYS_WITHHELD}

    def _grant(self, agent: str, credential: str, mode: str, policy_name: str) -> dict:
        # Checked again here because the setting may have changed during an approval wait.
        try:
            value = self.api_links.release(credential)
        except KeyWithheld:
            return self._deny_withheld(agent, credential, mode)
        except KeyError:
            self.audit.log(
                agent=agent,
                credential_requested=credential,
                policy_matched=policy_name,
                decision="denied",
                mode=mode,
                token_expiry=None,
            )
            return {
                "granted": False,
                "token": None,
                "token_expiry": None,
                "value": None,
                "reason": f"unknown credential '{credential}'",
            }
        token, expiry = issue_token(self.config.token_ttl_minutes)
        self.audit.log(
            agent=agent,
            credential_requested=credential,
            policy_matched=policy_name,
            decision="approved",
            mode=mode,
            token_expiry=expiry,
        )
        return {
            "granted": True,
            "token": token,
            "token_expiry": expiry,
            "value": value,
            "reason": f"auto-approved by policy '{policy_name}'",
        }

    async def _escalate(
        self, agent: str, credential: str, mode: str, policy_name: str, identity_guard=None
    ) -> dict:
        self.escalated_requests += 1
        self.audit.log(
            agent=agent,
            credential_requested=credential,
            policy_matched=policy_name,
            decision="escalated",
            mode=mode,
            token_expiry=None,
        )
        try:
            approved = await self.approvals.submit(
                agent, credential, timeout=self.config.escalation_timeout_seconds or None
            )
        except asyncio.TimeoutError:
            self.audit.log(
                agent=agent,
                credential_requested=credential,
                policy_matched=policy_name,
                decision="expired",
                mode=mode,
                token_expiry=None,
            )
            return {
                "granted": False,
                "token": None,
                "token_expiry": None,
                "value": None,
                "reason": "escalation timed out",
            }
        except ApprovalQueueFull:
            self.audit.log(
                agent=agent, credential_requested=credential, policy_matched="pending-limit",
                decision="denied", mode=mode, token_expiry=None,
            )
            return {"granted": False, "token": None, "token_expiry": None,
                    "value": None, "reason": TOO_MANY_PENDING}
        if approved:
            if identity_guard is not None and not identity_guard():
                return self._deny_inactive_identity(agent, credential)
            return self._grant(agent, credential, mode, f"manual:{policy_name}")
        self.audit.log(
            agent=agent,
            credential_requested=credential,
            policy_matched=policy_name,
            decision="denied",
            mode=mode,
            token_expiry=None,
        )
        return {
            "granted": False,
            "token": None,
            "token_expiry": None,
            "value": None,
            "reason": "denied by operator",
        }

    def list_policies(self) -> list[dict]:
        return self.engine.list_policies()

    def validate_policies(self) -> list[str]:
        return PolicyEngine.validate_file(self.config.policies_path)

    @staticmethod
    def _policy_audit_resource(name: object) -> str:
        if not isinstance(name, str) or not name.strip():
            safe_name = "invalid"
        else:
            safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name.strip())[:64] or "invalid"
        return f"{POLICY_PREFIX}{safe_name}"

    def _audit_policy_add(self, agent: str, resource: str, decision: str) -> None:
        self.audit.log(
            agent=agent, credential_requested=resource, policy_matched="operator-approval",
            decision=decision, mode=state.read_mode(self.config.state_path), token_expiry=None,
        )

    def _refuse_denied_policy(self, agent: str, resource: str, denied_by: str) -> dict:
        self._audit_policy_add(agent, resource, "denied")
        return {"added": False, "reason": f"The owner's rule '{denied_by}' denies this, so the policy would have no effect. A proposed policy cannot override it; "
                                          "the owner can change it in Permissions or the policy file."}

    async def add_policy(self, policy: dict, *, identity_guard=None, agent: str = "SYSTEM") -> dict:
        # Hard rule: policy mutation ALWAYS escalates, regardless of mode/policy.
        requested_revision = self.policy_revision
        requested_name = policy.get("name") if isinstance(policy, dict) else None
        resource = self._policy_audit_resource(requested_name)
        try:
            frozen_policy = json.loads(json.dumps(policy))
        except (TypeError, ValueError):
            self._audit_policy_add(agent, resource, "failed")
            return {"added": False, "reason": "policy must be JSON data"}
        if not isinstance(frozen_policy, dict):
            self._audit_policy_add(agent, resource, "failed")
            return {"added": False, "reason": "policy must be an object"}
        frozen_name = frozen_policy.get("name")
        resource = self._policy_audit_resource(frozen_name)
        if identity_guard is not None and not identity_guard():
            self._audit_policy_add(agent, resource, "denied")
            return {"added": False, "reason": f"Agent identity is no longer active; policy '{resource.removeprefix('policy.add:')}' was not added."}
        # Refused rather than warned about: the operator would approve a rule wider than it reads.
        unknown = PolicyEngine.unknown_settings([frozen_policy])
        if unknown:
            self._audit_policy_add(agent, resource, "failed")
            return {"added": False, "reason": "; ".join(unknown[:5])}
        self.total_requests += 1
        # Malformed proposals fail validation after review, as before.
        if not PolicyEngine.validate([frozen_policy]):
            try:
                _, saved = load_policies(self.config.policies_path)
            except (OSError, yaml.YAMLError, PolicyError, TypeError, ValueError):
                self._audit_policy_add(agent, resource, "failed")
                return {"added": False, "reason": "The policy file could not be read, so nothing can be added to it. The owner needs to fix it first."}
            _, denied_by = place_policy(saved["policies"], frozen_policy)
            if denied_by is not None:
                return self._refuse_denied_policy(agent, resource, denied_by)
        self.escalated_requests += 1
        self._audit_policy_add(agent, resource, "escalated")
        try:
            approved = await self.approvals.submit(
                agent,
                resource,
                timeout=self.config.escalation_timeout_seconds or None,
                details=json.dumps(frozen_policy, ensure_ascii=True, indent=2, sort_keys=True),
            )
        except asyncio.TimeoutError:
            self._audit_policy_add(agent, resource, "expired")
            return {"added": False, "reason": f"policy change escalation timed out for '{resource.removeprefix('policy.add:')}'"}
        except ApprovalQueueFull:
            self._audit_policy_add(agent, resource, "denied")
            return {"added": False, "reason": TOO_MANY_PENDING}
        if not approved:
            self._audit_policy_add(agent, resource, "denied")
            return {"added": False, "reason": f"policy '{resource.removeprefix('policy.add:')}' change denied by operator"}
        self._audit_policy_add(agent, resource, "approved")
        if requested_revision != self.policy_revision:
            self._audit_policy_add(agent, resource, "denied")
            return {"added": False, "reason": "Policy changed while approval was pending. Request a fresh review."}
        if identity_guard is not None and not identity_guard():
            self._audit_policy_add(agent, resource, "denied")
            return {"added": False, "reason": f"Agent identity is no longer active; policy '{resource.removeprefix('policy.add:')}' was not added."}

        try:
            errors = PolicyEngine.validate([frozen_policy])
            if errors:
                self._audit_policy_add(agent, resource, "failed")
                return {"added": False, "reason": f"invalid policy '{resource.removeprefix('policy.add:')}': {errors}"}
            # Decide from one read of the file, then save only if it still holds the same bytes.
            raw, doc = load_policies(self.config.policies_path)
            index, denied_by = place_policy(doc["policies"], frozen_policy)
            if denied_by is not None:
                return self._refuse_denied_policy(agent, resource, denied_by)
            doc["policies"].insert(index, frozen_policy)
            engine = replace_policies(self.config.policies_path, raw, doc)
            if engine is None:
                self._audit_policy_add(agent, resource, "denied")
                return {"added": False, "reason": "The policy file changed while this was being saved. Request a fresh review."}
            self.engine = engine
            self.invalidate_agent_requests()
        except (OSError, yaml.YAMLError, PolicyError, TypeError, ValueError):
            self._audit_policy_add(agent, resource, "failed")
            return {"added": False, "reason": f"could not apply policy '{resource.removeprefix('policy.add:')}'"}
        self._audit_policy_add(agent, resource, "completed")
        return {"added": True, "reason": f"policy '{resource.removeprefix('policy.add:')}' added"}

    def status(self) -> dict:
        return {
            "mode": state.read_mode(self.config.state_path),
            "policies": len(self.engine.list_policies()),
            "requests": self.total_requests,
            "escalated": self.escalated_requests,
            "uptime_seconds": int(
                (datetime.datetime.now() - self.start_time).total_seconds()
            ),
        }


def build_mcp(broker: Broker, *, auth=None, gmail_tools=None, github_tools=None, calendar_tools=None,
              trusted_agent: str = "agentgate-local") -> FastMCP:
    mcp = FastMCP("AgentGate", auth=auth, mask_error_details=True)

    def identity(supplied: str | None):
        """Resolve identity from the authenticated token or trusted launcher config."""
        if broker.agent_registry is not None:
            try:
                access = get_access_token()
            except Exception:
                return None, None
            token = access.token if access is not None else None
            metadata = broker.agent_registry.authenticate(token) if token else None
            if metadata is None or access.client_id != metadata["id"]:
                return None, None
            agent_id = metadata["id"]
            if supplied is not None and supplied != agent_id:
                return None, None
            def still_active() -> bool:
                current = broker.agent_registry.authenticate(token)
                return current is not None and current["id"] == agent_id
            return agent_id, still_active
        if supplied is not None and supplied != trusted_agent:
            return None, None
        return trusted_agent, lambda: True

    broker.resolve_agent_identity = identity

    def unauthorized():
        return {"ok": False, "reason": "Authenticated agent identity is missing, inactive, or does not match the request."}

    @mcp.tool(name="credential.request")
    async def credential_request(credential: str, agent: str | None = None) -> dict:
        resolved, guard = identity(agent)
        if resolved is None:
            return {"granted": False, "token": None, "token_expiry": None, "value": None,
                    "reason": "Authenticated agent identity is missing, inactive, or does not match the request."}
        return await broker.request_credential(resolved, credential, identity_guard=guard)

    @mcp.tool(name="policy.list")
    def policy_list(agent: str | None = None) -> list[dict]:
        if identity(agent)[0] is None:
            return []
        return broker.list_policies()

    @mcp.tool(name="policy.validate")
    def policy_validate(agent: str | None = None) -> dict:
        if identity(agent)[0] is None:
            return {"valid": False, "errors": ["Authenticated agent identity is missing, inactive, or does not match the request."]}
        errors = broker.validate_policies()
        warnings = [] if errors else PolicyEngine.from_file(broker.config.policies_path).warnings()
        return {"valid": not errors, "errors": errors, "warnings": warnings}

    @mcp.tool(name="policy.add")
    async def policy_add(policy: dict, agent: str | None = None) -> dict:
        resolved, guard = identity(agent)
        if resolved is None:
            return {"added": False, "reason": unauthorized()["reason"]}
        return await broker.add_policy(policy, identity_guard=guard, agent=resolved)

    @mcp.tool(name="broker.status")
    def broker_status(agent: str | None = None) -> dict:
        if identity(agent)[0] is None:
            return {}
        return broker.status()

    gmail_tools = register_gmail_tools(mcp, broker, identity_resolver=identity, **({'tools': gmail_tools} if gmail_tools else {}))
    from broker.github_tools import register_github_tools
    github_tools = register_github_tools(mcp, broker, tools=github_tools, identity_resolver=identity)
    from broker.calendar_tools import register_calendar_tools
    calendar_tools = register_calendar_tools(mcp, broker, tools=calendar_tools, identity_resolver=identity)
    from broker.accounts import Accounts
    broker.accounts = Accounts(broker, {'gmail': gmail_tools, 'github': github_tools, 'calendar': calendar_tools})

    @mcp.tool(name="accounts.list")
    def accounts_list(agent: str | None = None) -> dict:
        """List the accounts you can use with the gmail, github and calendar tools. Pass a name as account; without
        one, a tool uses the main account."""
        resolved = identity(agent)[0]
        if resolved is None:
            return unauthorized()
        return {"ok": True, "data": broker.accounts.for_agent(resolved)}

    from broker.api_tools import register_api_tools
    register_api_tools(mcp, broker, identity_resolver=identity)
    from broker.held import HeldRequests
    from broker.jobs import register_job_tools
    broker.held = HeldRequests(mcp, broker)
    register_job_tools(mcp, broker, identity_resolver=identity)
    return mcp
