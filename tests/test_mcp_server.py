import asyncio
import dataclasses
import pytest
import textwrap
from broker.config import Config
from broker.credential_store import CredentialStore
from broker.policy_engine import PolicyEngine, place_policy
from broker.audit import AuditLogger
from broker.approval import ApprovalQueue
from broker.mcp_server import Broker


def _make_broker(tmp_path, policy_body):
    pol = tmp_path / "policies.yaml"
    pol.write_text(textwrap.dedent(policy_body))
    env = {
        "POLICIES_PATH": str(pol),
        "STATE_PATH": str(tmp_path / "mode.json"),
        "LOGS_PATH": str(tmp_path / "audit.log"),
        "CREDENTIALS_PATH": str(tmp_path / "creds.json"),
        "AGENTGATE_MASTER_PASSWORD": "pw",
    }
    cfg = Config.from_env(env)
    store = CredentialStore(cfg.credentials_path, "pw")
    store.store("anthropic-api-key", "sk-secret")
    broker = Broker(
        config=cfg,
        store=store,
        engine=PolicyEngine.from_file(cfg.policies_path),
        audit=AuditLogger(cfg.logs_path),
        approvals=ApprovalQueue(),
    )
    return broker


_AUTO_POLICY = """
    policies:
      - name: cc-anthropic
        agent: claude-code
        credential: anthropic-api-key
        auto_approve: true
      - name: default-deny
        agent: "*"
        credential: "*"
        auto_approve: false
        escalate: true
"""


@pytest.mark.asyncio
async def test_auto_approve_returns_token_and_value(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    res = await broker.request_credential("claude-code", "anthropic-api-key")
    assert res["granted"] is True
    assert res["token"]
    assert res["value"] == "sk-secret"
    assert res["token_expiry"]


@pytest.mark.asyncio
async def test_unmatched_request_escalates_then_denied(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    task = asyncio.create_task(broker.request_credential("evil", "anthropic-api-key"))
    await asyncio.sleep(0)
    pending = broker.approvals.get_pending()
    assert pending is not None
    broker.approvals.resolve(pending, False)
    res = await task
    assert res["granted"] is False
    assert res["value"] is None


@pytest.mark.asyncio
async def test_manual_mode_escalates_even_for_auto_policy(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    from broker import state
    state.write_mode(broker.config.state_path, "manual")
    task = asyncio.create_task(broker.request_credential("claude-code", "anthropic-api-key"))
    await asyncio.sleep(0)
    pending = broker.approvals.get_pending()
    assert pending is not None
    broker.approvals.resolve(pending, True)
    res = await task
    assert res["granted"] is True
    assert res["value"] == "sk-secret"


@pytest.mark.asyncio
async def test_add_policy_always_escalates(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    # Even in AUTO mode, policy.add must escalate.
    task = asyncio.create_task(broker.add_policy({
        "name": "new", "agent": "x", "credential": "y", "auto_approve": True,
    }))
    await asyncio.sleep(0)
    pending = broker.approvals.get_pending()
    assert pending is not None
    broker.approvals.resolve(pending, True)
    res = await task
    assert res["added"] is True


@pytest.mark.asyncio
async def test_add_policy_rejects_invalid_policy_without_corrupting_file(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    # Capture original file content before any mutation attempt.
    original_content = open(broker.config.policies_path, "r", encoding="utf-8").read()

    # Submit a malformed policy (missing required 'credential' field).
    task = asyncio.create_task(broker.add_policy({
        "name": "bad", "agent": "x", "auto_approve": True,
    }))
    await asyncio.sleep(0)
    pending = broker.approvals.get_pending()
    assert pending is not None
    broker.approvals.resolve(pending, True)
    res = await task

    assert res["added"] is False
    # File must be byte-for-byte unchanged.
    assert open(broker.config.policies_path, "r", encoding="utf-8").read() == original_content
    # Engine must still work: returns the original 2 policies.
    assert len(broker.list_policies()) == 2


@pytest.mark.asyncio
async def test_add_policy_persists_valid_policy(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    task = asyncio.create_task(broker.add_policy({
        "name": "new", "agent": "x", "credential": "y", "auto_approve": True,
    }))
    await asyncio.sleep(0)
    pending = broker.approvals.get_pending()
    assert pending is not None
    broker.approvals.resolve(pending, True)
    res = await task

    assert res["added"] is True
    names = [p["name"] for p in broker.list_policies()]
    assert "new" in names
    decision = broker.engine.evaluate("x", "y")
    assert decision.policy_name == "new"


@pytest.mark.asyncio
async def test_escalation_times_out_and_denies(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    broker.config = dataclasses.replace(broker.config, escalation_timeout_seconds=0.01)
    # "evil" agent doesn't match the auto-approve policy -> escalates; no operator resolves it.
    res = await broker.request_credential("evil", "anthropic-api-key")
    assert res["granted"] is False
    assert res["value"] is None
    assert res["token"] is None
    log = (tmp_path / "audit.log").read_text()
    assert '"decision": "expired"' in log


@pytest.mark.asyncio
async def test_add_policy_times_out_without_modifying_file(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    broker.config = dataclasses.replace(broker.config, escalation_timeout_seconds=0.01)
    before = open(broker.config.policies_path, "r", encoding="utf-8").read()
    res = await broker.add_policy(
        {"name": "new", "agent": "x", "credential": "y", "auto_approve": True}
    )
    assert res["added"] is False
    after = open(broker.config.policies_path, "r", encoding="utf-8").read()
    assert before == after


def test_status_reports_mode_and_counts(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    s = broker.status()
    assert s["mode"] in ("auto", "manual")
    assert s["policies"] == 2
    assert s["requests"] == 0
    assert s["escalated"] == 0
    assert "uptime_seconds" in s


def _rule(name, agent, credential, effect='deny', window=None):
    rule = {'name': name, 'agent': agent, 'credential': credential,
            'auto_approve': effect == 'allow', 'escalate': effect == 'ask'}
    return {**rule, 'time_window': window} if window else rule


_NIGHT = {'start': '22:00', 'end': '06:00'}


@pytest.mark.parametrize('existing, new, expected', [
    # Nothing denies this: the new rule goes first.
    ([_rule('d', 'other', '*'), _rule('ask', '*', '*', 'ask')], _rule('n', 'x', 'y', 'allow'), (0, None)),
    # A deny covering the whole proposal leaves it no effect.
    ([_rule('d', 'x', 'y')], _rule('n', 'x', 'y', 'allow'), (0, 'd')),
    ([_rule('d', '*', '*')], _rule('n', 'x', 'y', 'ask'), (0, 'd')),
    ([_rule('w', 'x', 'y', window=_NIGHT), _rule('d', 'x', '*')], _rule('n', 'x', 'y', 'allow'), (0, 'd')),
    # A partial or timed deny keeps winning where it applies.
    ([_rule('d', 'x', 'y'), _rule('ask', '*', '*', 'ask')], _rule('n', '*', '*', 'allow'), (1, None)),
    ([_rule('d', '*', 'y'), _rule('ask', '*', '*', 'ask')], _rule('n', 'x', '*', 'allow'), (1, None)),
    ([_rule('d', 'x', 'y', window=_NIGHT), _rule('ask', '*', '*', 'ask')], _rule('n', 'x', 'y', 'allow'), (1, None)),
    # A deny that an earlier rule hides still counts, because the owner may remove that rule.
    ([_rule('ask', '*', '*', 'ask'), _rule('d', 'x', 'y')], _rule('n', 'x', 'y', 'allow'), (0, 'd')),
    ([_rule('ask', 'x', 'y', 'ask'), _rule('d', 'x', 'y')], _rule('n', 'x', '*', 'allow'), (2, None)),
    ([_rule('a', 'x', 'y', 'allow', _NIGHT), _rule('d', 'x', 'y')], _rule('n', 'x', 'y', 'allow'), (0, 'd')),
    # Only denies that apply during the proposal's own hours count, up to and including the end time.
    ([_rule('ask', 'x', 'y', 'ask', {'start': '09:00', 'end': '17:00'}), _rule('d', 'x', 'y', window=_NIGHT)],
     _rule('n', 'x', 'y', 'allow', {'start': '10:00', 'end': '11:00'}), (0, None)),
    ([_rule('ask', 'x', 'y', 'ask', {'start': '09:00', 'end': '17:00'}), _rule('d', 'x', 'y')],
     _rule('n', 'x', 'y', 'allow', {'start': '10:00', 'end': '11:00'}), (0, 'd')),
    ([_rule('d', 'x', 'y', window=_NIGHT), _rule('ask', '*', '*', 'ask')],
     _rule('n', 'x', 'y', 'allow', {'start': '06:00', 'end': '07:00'}), (1, None)),
    ([_rule('d', 'x', 'y', window=_NIGHT)], _rule('n', 'x', 'y', 'allow', {'start': '06:01', 'end': '07:00'}), (0, None)),
    # Timed denies that together cover the proposal's hours leave it no effect.
    ([_rule('d', 'x', 'y', window=_NIGHT)], _rule('n', 'x', 'y', 'allow', {'start': '23:00', 'end': '05:00'}), (0, 'd')),
    ([_rule('d', 'x', 'y', window=_NIGHT), _rule('d2', 'x', '*', window={'start': '05:00', 'end': '22:30'})],
     _rule('n', 'x', 'y', 'allow'), (0, 'd2')),
    # A new deny always goes first.
    ([_rule('d', 'x', 'y')], _rule('n', 'x', 'y'), (0, None)),
])
def test_a_proposed_rule_never_goes_ahead_of_a_deny_it_overlaps(existing, new, expected):
    assert place_policy(existing, new) == expected


@pytest.mark.asyncio
async def test_policy_covered_by_a_deny_is_refused_without_asking(tmp_path):
    broker = _make_broker(tmp_path, """
        policies:
          - {name: owner-deny, agent: x, credential: y, auto_approve: false, escalate: false}
    """)
    before = open(broker.config.policies_path).read()
    result = await broker.add_policy({'name': 'n', 'agent': 'x', 'credential': 'y', 'auto_approve': True}, agent='x')
    assert not result['added'] and 'owner-deny' in result['reason']
    assert broker.approvals.pending_count() == 0
    assert open(broker.config.policies_path).read() == before
    assert '"decision": "denied"' in (tmp_path / 'audit.log').read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize('edited, reason', [
    ('policies:\n- {name: late, agent: x, credential: y, auto_approve: false, escalate: false}\n', 'late'),
    ('policies: [', 'could not be read')])
async def test_policy_is_checked_against_the_saved_file_before_asking(tmp_path, edited, reason):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    (tmp_path / 'policies.yaml').write_text(edited)
    proposal = {'name': 'n', 'agent': 'x', 'credential': 'y', 'auto_approve': True}
    result = await asyncio.wait_for(broker.add_policy(proposal), 5)  # asking would wait forever
    assert not result['added'] and reason in result['reason']
    assert broker.approvals.pending_count() == 0 and broker.escalated_requests == 0
    assert (tmp_path / 'policies.yaml').read_text() == edited


@pytest.mark.asyncio
async def test_approved_wildcard_policy_leaves_an_explicit_deny_standing(tmp_path):
    broker = _make_broker(tmp_path, """
        policies:
          - {name: owner-deny, agent: x, credential: y, auto_approve: false, escalate: false}
          - {name: default, agent: "*", credential: "*", auto_approve: false, escalate: true}
    """)
    task = asyncio.create_task(broker.add_policy({'name': 'all', 'agent': '*', 'credential': '*', 'auto_approve': True}))
    await asyncio.sleep(0)
    broker.approvals.resolve(broker.approvals.get_pending(), True)
    assert (await task)['added'] is True
    assert broker.engine.evaluate('x', 'y').policy_name == 'owner-deny'
    assert broker.engine.evaluate('x', 'z').policy_name == 'all'


@pytest.mark.asyncio
async def test_deny_written_to_the_file_while_approval_waits_still_wins(tmp_path):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    task = asyncio.create_task(broker.add_policy({'name': 'n', 'agent': 'x', 'credential': 'y', 'auto_approve': True}))
    await asyncio.sleep(0)
    edited = 'policies:\n- {name: late, agent: x, credential: y, auto_approve: false, escalate: false}\n'
    (tmp_path / 'policies.yaml').write_text(edited)
    broker.approvals.resolve(broker.approvals.get_pending(), True)
    result = await task
    assert not result['added'] and 'late' in result['reason']
    assert (tmp_path / 'policies.yaml').read_text() == edited


def test_placed_rules_match_what_evaluation_decides():
    """No placement changes a denied decision, at any minute or just after it."""
    import datetime
    import itertools
    windows = [None, {'start': '09:00', 'end': '17:00'}, _NIGHT]
    rules = [_rule('r', agent, 'y', effect, window) for agent in ('x', '*') for effect in ('allow', 'ask', 'deny') for window in windows]
    moments = [datetime.time(hour, minute, second) for hour in (0, 6, 9, 12, 17, 22) for minute in (0, 1) for second in (0, 1)]
    for first, second, new in itertools.product(rules, rules, [rule for rule in rules if rule['auto_approve']]):
        existing = [{**first, 'name': 'first'}, {**second, 'name': 'second'}]
        new = {**new, 'name': 'new'}
        index, denied_by = place_policy(existing, new)
        before, after = PolicyEngine(existing), PolicyEngine(existing[:index] + [new] + existing[index:])
        for agent, now in itertools.product(('x', 'z'), moments):
            old = before.evaluate(agent, 'y', now)
            if denied_by is None and not old.auto_approve and not old.escalate:
                assert after.evaluate(agent, 'y', now) == old, (existing, new, now)
            # Removing the first rule later must not let the new one past the second.
            old = PolicyEngine(existing[1:]).evaluate(agent, 'y', now)
            if denied_by is None and not old.auto_approve and not old.escalate:
                kept = [rule for rule in existing[:index] + [new] + existing[index:] if rule['name'] != 'first']
                assert PolicyEngine(kept).evaluate(agent, 'y', now) == old, (existing, new, now)


@pytest.mark.asyncio
async def test_deny_saved_just_before_the_file_is_replaced_is_kept(tmp_path, monkeypatch):
    broker = _make_broker(tmp_path, _AUTO_POLICY)
    edited = 'policies:\n- {name: late, agent: x, credential: y, auto_approve: false, escalate: false}\n'
    load = PolicyEngine.from_file.__func__

    def owner_saves_first(cls, path):
        (tmp_path / 'policies.yaml').write_text(edited)
        return load(cls, path)
    monkeypatch.setattr(PolicyEngine, 'from_file', classmethod(owner_saves_first))
    task = asyncio.create_task(broker.add_policy({'name': 'n', 'agent': 'x', 'credential': 'y', 'auto_approve': True}))
    await asyncio.sleep(0)
    broker.approvals.resolve(broker.approvals.get_pending(), True)
    result = await task
    assert not result['added'] and 'changed' in result['reason']
    assert (tmp_path / 'policies.yaml').read_text() == edited
    assert not list(tmp_path.glob('.agentgate-policies-*'))
