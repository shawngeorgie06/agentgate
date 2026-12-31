"""GitHub provider and tool boundary tests. All HTTP is mocked."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib
import json
import threading

import httplib2
import pytest
from fastmcp import Client, FastMCP
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from broker.github_tools import GitHubTools, register_github_tools
from broker.integrations.github import (
    ACCOUNT_NAME,
    TOKEN_NAME,
    GitHub,
    GitHubError,
)
from broker.main import build_broker
from broker.policy_engine import PolicyEngine
from tests.test_main import _cfg


class MemoryStore:
    def __init__(self, token="fine-grained-token"):
        self.values = {TOKEN_NAME: token} if token else {}

    def store(self, key, value):
        self.values[key] = value

    def update(self, values, *, delete=()):
        for key in delete: self.values.pop(key, None)
        self.values.update(values)

    def retrieve(self, key):
        if key not in self.values:
            raise KeyError(key)
        return self.values[key]

    def delete(self, key):
        del self.values[key]

    def list_names(self):
        return sorted(self.values)


class Response:
    def __init__(self, status=200, data=None, *, text=None, headers=None):
        self.status_code = status
        self._data = data
        self.text = text or ""
        self.headers = headers or {}

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class Session:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        next_response = self.responses.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response


def provider(responses=None, token="fine-grained-token"):
    store = MemoryStore(token)
    session = Session(responses)
    return GitHub(store, request_session=session), store, session


def test_account_and_repo_reads_use_fixed_api_and_safe_headers():
    github, _, session = provider([
        Response(data={"login": "octocat", "id": 1, "email": "private@example.test"}),
        Response(data=[{"id": 42, "name": "demo", "full_name": "octocat/demo", "private": False}]),
    ])
    assert github.call("account") == {"login": "octocat", "id": 1}
    assert github.call("repos", per_page=50, page=2) == [
        {"id": 42, "name": "demo", "full_name": "octocat/demo", "private": False}
    ]
    method, url, options = session.calls[0]
    assert method == "GET" and url == "https://api.github.com/user"
    assert options["headers"] == {
        "Authorization": "Bearer fine-grained-token",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    assert options["timeout"] == 30
    assert options["allow_redirects"] is False


def test_read_file_decodes_small_text_without_following_download_url():
    payload = base64.b64encode("hello, GitHub\n".encode()).decode()
    github, _, session = provider([Response(data={
        "type": "file", "encoding": "base64", "size": 14,
        "content": payload, "download_url": "https://attacker.invalid/secret",
    })])
    result = github.call("read_file", owner="octocat", repo="demo", path="docs/hello world.md", ref="main")
    assert result == {"path": "docs/hello world.md", "ref": "main", "content": "hello, GitHub\n", "size": 14}
    assert session.calls[0][1] == "https://api.github.com/repos/octocat/demo/contents/docs/hello%20world.md"
    assert session.calls[0][2]["params"] == {"ref": "main"}
    assert len(session.calls) == 1


@pytest.mark.parametrize("owner,repo,path", [
    ("../evil", "repo", "README.md"), ("owner", "repo?x=1", "README.md"),
    ("owner", "repo", "../secret"), ("owner", "repo", "/etc/passwd"),
    ("owner", "repo", "a/../../secret"),
])
def test_rejects_path_traversal_or_url_control(owner, repo, path):
    github, _, session = provider([])
    with pytest.raises(GitHubError):
        github.call("read_file", owner=owner, repo=repo, path=path)
    assert not session.calls


@pytest.mark.parametrize("per_page,page", [(0, 1), (101, 1), (20, 0), (20, -1), (20, 10001)])
def test_rejects_unbounded_pagination(per_page, page):
    github, _, session = provider([])
    with pytest.raises(GitHubError):
        github.call("repos", per_page=per_page, page=page)
    assert not session.calls


def test_http_errors_never_echo_provider_body_headers_or_token():
    secret = "ghp_super_secret"
    github, _, session = provider([
        Response(status=401, data={"message": secret}, text=secret, headers={"Authorization": secret})
    ], token=secret)
    with pytest.raises(GitHubError) as caught:
        github.call("account")
    assert "authorization needs renewal" in str(caught.value)
    assert secret not in str(caught.value)


def test_call_reads_encrypted_store_fresh_and_disconnect_suspends():
    github, store, session = provider([Response(data={"login": "first", "id": 1}), Response(data={"login": "second", "id": 2})])
    github.call("account")
    store.store(TOKEN_NAME, "rotated")
    github.call("account")
    assert session.calls[0][2]["headers"]["Authorization"] == "Bearer fine-grained-token"
    assert session.calls[1][2]["headers"]["Authorization"] == "Bearer rotated"
    github._suspended = True
    with pytest.raises(GitHubError):
        github.call("account")
    assert len(session.calls) == 2


def test_revoked_read_guard_after_waiting_for_transport_lock_prevents_get():
    github, _, session = provider([])
    entered = threading.Event()
    active = True
    result = []

    def request():
        entered.set()
        try:
            result.append(github.call("repos", before_dispatch=lambda: (_ for _ in ()).throw(GitHubError("revoked")) if not active else None))
        except GitHubError as exc:
            result.append(str(exc))

    github._lock.acquire()
    worker = threading.Thread(target=request)
    worker.start()
    assert entered.wait(1)
    active = False
    github._lock.release()
    worker.join(2)
    assert not worker.is_alive()
    assert result == ["revoked"]
    assert session.calls == []


def test_connect_validates_candidate_before_replacing_existing_credentials():
    github, store, session = provider([Response(status=401, data={"message": "bad"})])
    with pytest.raises(GitHubError):
        github.connect("invalid-candidate")
    assert store.retrieve(TOKEN_NAME) == "fine-grained-token"
    assert ACCOUNT_NAME not in store.list_names()
    assert session.calls[0][2]["headers"]["Authorization"] == "Bearer invalid-candidate"


def test_connect_persists_only_safe_account_metadata():
    github, store, session = provider([Response(data={"login": "octocat", "id": 1, "email": "hidden@example.test"})], token=None)
    assert github.connect("fine-grained-token") == {"login": "octocat", "id": 1}
    assert store.retrieve(TOKEN_NAME) == "fine-grained-token"
    assert json.loads(store.retrieve(ACCOUNT_NAME)) == {"login": "octocat", "id": 1}
    assert "hidden@example.test" not in json.dumps(store.values)


def test_info_reports_cached_safe_account_without_network_calls():
    github, store, session = provider([])
    store.store(ACCOUNT_NAME, json.dumps({"login": "octocat", "id": 1}))
    assert github.info() == {"service": "github", "status": "connected", "account": {"login": "octocat", "id": 1}}
    assert session.calls == []


def test_post_does_not_follow_redirect_or_retry_after_uncertain_failure():
    github, _, session = provider([Response(status=502, text="sensitive response")])
    with pytest.raises(GitHubError):
        github.call("create_issue", owner="octocat", repo="demo", title="Bug", body="Details")
    assert len(session.calls) == 1
    assert session.calls[0][0] == "POST"
    assert session.calls[0][1] == "https://api.github.com/repos/octocat/demo/issues"
    assert session.calls[0][2]["allow_redirects"] is False


def broker_tools(tmp_path, responses):
    broker = build_broker(_cfg(tmp_path), "pw")
    broker.engine = PolicyEngine([{
        "name": "github-read", "agent": "agent-a", "credential": "*",
        "auto_approve": True, "escalate": False,
    }])
    github = GitHub(broker.store, request_session=Session(responses))
    broker.store.store(TOKEN_NAME, "fine-grained-token")
    return broker, github, GitHubTools(broker, github)


async def pending(broker):
    async with asyncio.timeout(3):
        while broker.approvals.get_pending() is None:
            await asyncio.sleep(0.01)
    return broker.approvals.get_pending()


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_issue_create_always_requires_approval_and_freezes_exact_payload(tmp_path, approve):
    broker, github, tools = broker_tools(tmp_path, [
        Response(data={"number": 9, "html_url": "https://github.com/octocat/demo/issues/9"}),
    ])
    issue = {"owner": "octocat", "repo": "demo", "title": "Exact title", "body": "Exact body", "request_id": "request-1234567890"}
    task = asyncio.create_task(tools.create_issue("agent-a", **issue))
    request = await pending(broker)
    frozen = json.loads(request.details)
    assert request.credential == "github:write"
    assert frozen == {"owner": "octocat", "repo": "demo", "title": "Exact title", "body": "Exact body"}
    assert github._session.calls == []  # issue POST waits for approval
    issue.update(title="Changed while approval is pending", body="Changed body")
    broker.approvals.resolve(request, approve)
    result = await task
    assert result["ok"] is approve
    assert len(github._session.calls) == int(approve)
    if approve:
        assert github._session.calls[0][2]["json"] == {"title": "Exact title", "body": "Exact body"}
    assert "Exact body" not in open(broker.config.logs_path).read()


@pytest.mark.asyncio
async def test_expired_issue_approval_never_dispatches(tmp_path):
    broker, github, tools = broker_tools(tmp_path, [Response(data={"number": 9})])
    broker.config = dataclasses.replace(broker.config, escalation_timeout_seconds=0.01)
    result = await tools.create_issue(
        "agent-a", owner="octocat", repo="demo", title="Expired", body="Body",
        request_id="request-1234567890",
    )
    assert result["ok"] is False
    assert "timed out" in result["reason"]
    assert github._session.calls == []


@pytest.mark.asyncio
async def test_issue_attempt_id_is_persisted_before_dispatch_and_duplicate_is_blocked(tmp_path):
    broker, github, tools = broker_tools(tmp_path, [
        TimeoutError("response loss after server may have created issue"),
    ])
    task = asyncio.create_task(tools.create_issue(
        "agent-a", owner="octocat", repo="demo", title="Possible duplicate", body="Body",
        request_id="request-1234567890",
    ))
    request = await pending(broker)
    broker.approvals.resolve(request, True)
    result = await task
    assert result["ok"] is False
    assert "uncertain" in result["reason"].lower()
    restarted_tools = GitHubTools(broker, github)
    again = await restarted_tools.create_issue(
        "agent-a", owner="octocat", repo="demo", title="Possible duplicate", body="Body",
        request_id="request-1234567890",
    )
    assert again["ok"] is False
    assert len(github._session.calls) == 1


@pytest.mark.asyncio
async def test_issue_request_ids_belong_to_one_agent_and_older_records_still_count(tmp_path):
    broker, github, tools = broker_tools(tmp_path, [Response(data={"number": 9}), Response(data={"number": 10})])
    issue = {"owner": "octocat", "repo": "demo", "title": "T", "body": "B", "request_id": "request-1234567890"}
    for agent in ("agent-a", "agent-b"):
        task = asyncio.create_task(tools.create_issue(agent, **issue))
        broker.approvals.resolve(await pending(broker), True)
        assert (await task)["ok"] is True
    # Saved before request IDs included the agent.
    tools._attempts.add(tools.attempt_key("request-older-version"))
    refused = await tools.create_issue("agent-a", **{**issue, "request_id": "request-older-version"})
    assert refused["ok"] is False and "already has an attempt" in refused["reason"]
    assert len(github._session.calls) == 2


@pytest.mark.asyncio
async def test_registration_requires_trusted_identity_resolver(tmp_path):
    broker, github, _ = broker_tools(tmp_path, [])
    mcp = FastMCP("GitHub identity test")
    with pytest.raises(ValueError):
        register_github_tools(mcp, broker, github)


@pytest.mark.asyncio
async def test_registered_read_tool_uses_server_resolved_identity(tmp_path):
    broker, github, _ = broker_tools(tmp_path, [Response(data=[{"id": 5, "name": "demo", "full_name": "octocat/demo", "private": False}])])
    mcp = FastMCP("GitHub tool test")
    register_github_tools(mcp, broker, github, identity_resolver=lambda _supplied: ("agent-a", lambda: True))
    async with Client(mcp) as client:
        result = (await client.call_tool("github.repos", {"agent": "attacker", "per_page": 10, "page": 1})).data
    assert result["ok"] is True
    assert github._session.calls[0][2]["headers"]["Authorization"] == "Bearer fine-grained-token"


@pytest.mark.asyncio
async def test_token_change_after_issue_approval_never_dispatches(tmp_path):
    broker, github, tools = broker_tools(tmp_path, [Response(data={"number": 9})])
    issue = {"owner": "octocat", "repo": "demo", "title": "T", "body": "B", "request_id": "request-1234567890"}
    task = asyncio.create_task(tools.create_issue("agent-a", **issue))
    request = await pending(broker)
    # A replacement token is connected through the real path while approval waits.
    github._session.responses.insert(0, Response(data={"login": "other-account", "id": 2}))
    await asyncio.to_thread(github.connect, "replacement-token")
    broker.approvals.resolve(request, True)
    result = await task
    assert result["ok"] is False
    assert [call[0] for call in github._session.calls] == ["GET"]


@pytest.mark.asyncio
async def test_access_change_during_ledger_write_never_dispatches(tmp_path):
    broker, github, tools = broker_tools(tmp_path, [Response(data={"number": 9})])
    active = {"value": True}
    original = broker.store.store

    def store(name, value):
        original(name, value)
        if name == tools._ledger_name:
            active["value"] = False
    broker.store.store = store
    issue = {"owner": "octocat", "repo": "demo", "title": "T", "body": "B", "request_id": "request-1234567890"}
    task = asyncio.create_task(tools.create_issue("agent-a", identity_guard=lambda: active["value"], **issue))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result["ok"] is False
    assert github._session.calls == []
    # The attempt stays recorded, so a retry is refused rather than duplicated.
    assert "request-1234567890" not in json.dumps(sorted(tools._attempts))
    assert tools._attempts


@pytest.mark.parametrize("notice", [GitHub.check, lambda github: github.call("account")])
def test_a_renamed_account_is_noticed(notice):
    renamed = {"login": "new-name", "id": 7}
    github, store, _ = provider([Response(data=renamed), Response(data=renamed)])
    store.store(ACCOUNT_NAME, json.dumps({"login": "old-name", "id": 7}))
    notice(github)
    notice(github)
    assert github.info()["account"]["login"] == "new-name"  # what a comment approval shows
    # Approvals that still show the old login fail their check before anything is sent.
    assert github._connection_generation == 1


def test_a_refused_token_is_remembered_until_one_works():
    account = {"login": "octocat", "id": 7}
    github, store, _ = provider([Response(status=401), Response(status=500), Response(data=account), Response(status=500), Response(status=401), Response(data=account)])
    store.store(ACCOUNT_NAME, json.dumps(account))
    assert github.check()["status"] == "needs_reconnect" and github.refused
    info = github.info()  # the page says what is wrong, and with which account
    assert info["account"]["login"] == "octocat" and "needs renewal" in info["error"]
    # A failure that says nothing about the token changes nothing.
    assert github.check()["status"] == "needs_reconnect" and github.refused
    assert github.check()["status"] == "connected" and not github.refused
    assert github.check()["status"] == "unavailable" and not github.refused
    with pytest.raises(GitHubError):
        github.call("account")
    assert github.refused
    github.connect("new-fine-grained-token")
    assert not github.refused


@pytest.mark.parametrize("module, name", [("gmail", "Gmail"), ("calendar", "Calendar")])
@pytest.mark.parametrize("error", [RefreshError("no"), HttpError(httplib2.Response({"status": 401}), b"")])
def test_google_refusals_are_remembered(module, name, error):
    integration = importlib.import_module(f"broker.integrations.{module}")

    def refused():
        raise error
    service = getattr(integration, name)(MemoryStore(), service_factory=refused)
    assert not service.refused
    with pytest.raises(Exception, match="needs renewal"):
        service.call("account")
    assert service.refused


@pytest.mark.parametrize("module, name", [("gmail", "Gmail"), ("calendar", "Calendar")])
def test_a_passing_problem_at_google_is_not_a_refusal(module, name):
    def unavailable():
        raise RefreshError("temporarily unavailable", retryable=True)
    service = getattr(importlib.import_module(f"broker.integrations.{module}"), name)(MemoryStore(), service_factory=unavailable)
    with pytest.raises(Exception, match="could not be reached"):
        service.call("account")
    assert not service.refused


@pytest.mark.asyncio
@pytest.mark.parametrize("status,decision", [(401, "failed"), (422, "failed"), (409, "uncertain"), (502, "uncertain")])
async def test_an_issue_github_refused_is_not_called_uncertain(tmp_path, status, decision):
    broker, _, tools = broker_tools(tmp_path, [Response(status=status)])
    task = asyncio.create_task(tools.create_issue("agent-a", owner="octocat", repo="demo", title="T", body="B",
                                                  request_id="request-1234567890"))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result["ok"] is False and ("uncertain" in result["reason"]) is (decision == "uncertain")
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])["decision"] == decision
