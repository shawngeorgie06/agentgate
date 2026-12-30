"""Pull request reads and comments. All HTTP is mocked."""
from __future__ import annotations

import asyncio
import json
import types

import pytest
from fastmcp import Client, FastMCP

from broker.github_tools import GitHubTools, register_github_tools
from broker.imessage_approval_text import announcement
from broker.integrations.github import ACCOUNT_NAME, GitHubError
from tests.test_github import Response, broker_tools, pending, provider

SHA = "a" * 40
REPO = {"owner": "octocat", "repo": "demo"}
COMMENT = {**REPO, "number": 7, "body": "Looks good.\n\nOne question.", "request_id": "request-1234567890"}
CREATED = {"id": 99, "html_url": "https://github.com/octocat/demo/issues/7#issuecomment-99"}
USER = {"login": "octocat", "id": 1, "email": "private@example.test"}


def test_pull_returns_only_the_chosen_fields():
    github, _, session = provider([Response(data={
        "number": 7, "title": "Fix", "user": USER, "mergeable": None, "body": "Why",
        "head": {"label": "octocat:fix", "ref": "fix", "sha": SHA, "repo": {"private_field": 1}},
        "base": {"label": "octocat:main", "ref": "main", "sha": "b" * 40}, "_links": {"self": "x"},
    })])
    assert github.call("pull", **REPO, number=7) == {
        "number": 7, "title": "Fix", "user": {"login": "octocat", "id": 1}, "mergeable": None, "body": "Why",
        "head": {"label": "octocat:fix", "ref": "fix", "sha": SHA},
        "base": {"label": "octocat:main", "ref": "main", "sha": "b" * 40},
    }
    assert session.calls[0][:2] == ("GET", "https://api.github.com/repos/octocat/demo/pulls/7")


@pytest.mark.parametrize("operation,arguments,path,extra", [
    ("pulls", {"state": "all"}, "pulls", {"state": "all"}),
    ("pull_files", {"number": 7}, "pulls/7/files", {}),
    ("pull_reviews", {"number": 7}, "pulls/7/reviews", {}),
    ("pull_review_comments", {"number": 7}, "pulls/7/comments", {}),
    ("comments", {"number": 7}, "issues/7/comments", {}),
    ("workflow_runs", {"commit": SHA}, "actions/runs", {"head_sha": SHA}),
])
def test_lists_use_fixed_paths_and_one_bounded_page(operation, arguments, path, extra):
    rows = [{"id": 1, "user": USER, "secret_field": "x"}]
    github, _, session = provider([Response(data={"workflow_runs": rows} if operation == "workflow_runs" else rows)])
    result = github.call(operation, **REPO, **arguments, limit=10, page=2)
    assert len(result) == 1 and "secret_field" not in result[0] and "private@example.test" not in json.dumps(result)
    method, url, options = session.calls[0]
    assert (method, url) == ("GET", "https://api.github.com/repos/octocat/demo/" + path)
    assert options["params"] == {**extra, "per_page": 10, "page": 2}
    assert len(session.calls) == 1


@pytest.mark.parametrize("operation,arguments", [
    ("pulls", {"state": "merged"}), ("pulls", {"limit": 101}), ("pulls", {"page": 0}), ("pulls", {"owner": "../x"}),
    ("pull", {"number": 0}), ("pull", {"number": True}), ("pull", {"number": "7/merge"}), ("pull", {}),
    ("pull_files", {"number": -1}), ("comments", {"number": 2**31}),
    ("workflow_runs", {"commit": "main"}), ("workflow_runs", {"commit": SHA + "\n"}), ("workflow_runs", {}),
    ("create_comment", {"number": 7, "body": "  "}), ("create_comment", {"number": 7, "body": "x" * 65537}),
])
def test_bad_arguments_never_reach_github(operation, arguments):
    github, _, session = provider([])
    with pytest.raises(GitHubError):
        github.call(operation, **{**REPO, **arguments})
    assert not session.calls


def test_line_comments_keep_their_side_and_range():
    place = {"path": "a.py", "line": None, "side": "LEFT", "start_line": None, "start_side": "LEFT",
             "original_line": 12, "original_start_line": 10}
    github, _, _ = provider([Response(data=[{"id": 1, **place, "diff_hunk": "x"}])])
    assert github.call("pull_review_comments", **REPO, number=7) == [{"id": 1, **place}]


def test_large_and_missing_diffs_are_marked():
    github, _, _ = provider([Response(data=[
        {"filename": "big", "patch": "x" * 20_001}, {"filename": "small", "patch": "x" * 20_000}, {"filename": "image.png"},
    ])])
    big, small, image = github.call("pull_files", **REPO, number=7)
    assert big["patch_truncated"] is True and len(big["patch"]) == 20_000
    assert small == {"filename": "small", "patch": "x" * 20_000}
    assert image == {"filename": "image.png", "patch_available": False}


@pytest.mark.parametrize("data", [{"message": "odd"}, [None], None])
def test_unexpected_list_replies_are_errors(data):
    github, _, _ = provider([Response(data=data)])
    with pytest.raises(GitHubError, match="unexpected"):
        github.call("comments", **REPO, number=7)


def test_forbidden_reply_mentions_the_token_permission_only_for_403():
    github, _, _ = provider([Response(status=403, text="private"), Response(status=404)])
    with pytest.raises(GitHubError, match="missing a permission"):
        github.call("pull", **REPO, number=7)
    with pytest.raises(GitHubError) as missing:
        github.call("pull", **REPO, number=7)
    assert str(missing.value) == "GitHub API request failed (HTTP 404)."


def commenting(tmp_path, responses):
    broker, github, tools = broker_tools(tmp_path, responses)
    broker.store.store(ACCOUNT_NAME, json.dumps({"login": "octocat", "id": 1}))
    return broker, github, tools


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_comment_always_needs_approval_of_the_exact_text(tmp_path, approve):
    broker, github, tools = commenting(tmp_path, [Response(data=CREATED)])
    values = dict(COMMENT)
    task = asyncio.create_task(tools.create_comment("agent-a", **values))
    request = await pending(broker)
    assert request.credential == "github:write"
    assert json.loads(request.details) == {"comment": {
        "account": "octocat", **REPO, "number": 7, "url": "https://github.com/octocat/demo/issues/7", "body": COMMENT["body"]}}
    assert github._session.calls == []
    values["body"] = "Changed while waiting"
    broker.approvals.resolve(request, approve)
    result = await task
    assert result["ok"] is approve
    assert len(github._session.calls) == int(approve)
    if approve:
        assert result["data"] == CREATED
        method, url, options = github._session.calls[0]
        assert (method, url) == ("POST", "https://api.github.com/repos/octocat/demo/issues/7/comments")
        assert options["json"] == {"body": COMMENT["body"]}
    assert "One question" not in open(broker.config.logs_path).read()


@pytest.mark.asyncio
async def test_uncertain_comment_is_never_sent_twice_but_other_agents_can_use_the_same_id(tmp_path):
    broker, github, tools = commenting(tmp_path, [TimeoutError("lost reply"), Response(data=CREATED)])

    async def approved(tools, agent):
        task = asyncio.create_task(tools.create_comment(agent, **COMMENT))
        broker.approvals.resolve(await pending(broker), True)
        return await task

    broker.engine.policies = []
    first = await approved(tools, "agent-a")
    assert first["ok"] is False and "uncertain" in first["reason"]
    restarted = GitHubTools(broker, github)
    again = await restarted.create_comment("agent-a", **COMMENT)
    assert again["ok"] is False and "already has an attempt" in again["reason"]
    assert len(github._session.calls) == 1
    assert (await approved(restarted, "agent-b"))["ok"] is True


@pytest.mark.asyncio
async def test_account_change_while_a_comment_waits_cancels_it(tmp_path):
    broker, github, tools = commenting(tmp_path, [Response(data={"login": "other", "id": 2}), Response(data=CREATED)])
    task = asyncio.create_task(tools.create_comment("agent-a", **COMMENT))
    request = await pending(broker)
    await asyncio.to_thread(github.connect, "replacement-token")
    broker.approvals.resolve(request, True)
    assert (await task)["ok"] is False
    assert [call[0] for call in github._session.calls] == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"request_id": "short"}, {"number": 0}, {"number": True}, {"body": " \n"}, {"body": None}, {"repo": "a/b"},
])
async def test_impossible_comments_are_refused_before_asking(tmp_path, change):
    broker, github, tools = commenting(tmp_path, [])
    result = await asyncio.wait_for(tools.create_comment("agent-a", **{**COMMENT, **change}), 2)
    assert result["ok"] is False and broker.approvals.get_pending() is None and github._session.calls == []


@pytest.mark.asyncio
async def test_registered_tools_use_the_server_identity_and_read_permission(tmp_path):
    broker, github, _ = commenting(tmp_path, [Response(data=[])] * 5 + [Response(data={"number": 7}), Response(data={"workflow_runs": []})])
    seen = []
    original = broker.engine.evaluate
    broker.engine.evaluate = lambda agent, resource, *a, **k: (seen.append((agent, resource)), original(agent, resource, *a, **k))[1]
    mcp = FastMCP("GitHub pull request test")
    register_github_tools(mcp, broker, github, identity_resolver=lambda _claimed: ("agent-a", lambda: True))
    async with Client(mcp) as client:
        for name, extra in [("pulls", {}), ("pull_files", {"number": 7}), ("pull_reviews", {"number": 7}),
                            ("pull_review_comments", {"number": 7}), ("comments", {"number": 7}),
                            ("pull", {"number": 7}), ("workflow_runs", {"commit": SHA})]:
            result = (await client.call_tool("github." + name, {"agent": "attacker", **REPO, **extra})).data
            assert result["ok"] is True, (name, result)
    assert set(seen) == {("agent-a", "github:read")}
    assert {call[0] for call in github._session.calls} == {"GET"}


@pytest.mark.asyncio
async def test_unknown_identity_cannot_comment(tmp_path):
    broker, github, _ = commenting(tmp_path, [])
    mcp = FastMCP("GitHub identity test")
    register_github_tools(mcp, broker, github, identity_resolver=lambda _claimed: (None, None))
    async with Client(mcp) as client:
        result = (await client.call_tool("github.create_comment", COMMENT)).data
    assert result["ok"] is False and broker.approvals.get_pending() is None and github._session.calls == []


REVIEW = {"account": "octocat", **REPO, "number": 7, "url": "https://github.com/octocat/demo/issues/7", "body": "First\nSecond"}


def announced(details):
    return announcement(types.SimpleNamespace(credential="github:write", details=json.dumps(details), approval_code="a1b2c3"), "helper")


@pytest.mark.parametrize("ending", ["", "\n"])
def test_text_approval_shows_the_whole_comment(ending):
    text, approvable = announced({"comment": {**REVIEW, "body": REVIEW["body"] + ending}})
    assert approvable is True
    for part in ("Comment as: octocat", "On: octocat/demo #7", "First", "Second"):
        assert part in text


@pytest.mark.parametrize("details", [
    {"comment": {**REVIEW, "account": None}},
    {"comment": {**REVIEW, "number": "7"}},
    {"comment": {**REVIEW, "owner": "octo cat"}},
    {"comment": {**REVIEW, "body": "x" * 60_000}},
    {"comment": {**REVIEW, "body": "hidden \u202e text"}},
    {"comment": {**REVIEW, "body": "Looks good." + "\n" * 60_000}},
    {"comment": {**REVIEW, "extra": "unseen"}},
    {"comment": REVIEW, "title": "unseen"},
    {"comment": "text"},
])
def test_text_approval_is_refused_when_the_comment_cannot_be_shown_in_full(details):
    text, approvable = announced(details)
    assert approvable is False and "dashboard" in text
