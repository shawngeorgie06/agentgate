"""Trusted identity, policy, and approval boundary for GitHub MCP tools."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastmcp import FastMCP

from broker.connector import REQUEST_ID_RULE, ConnectorTools, account_caller, agent_resolver, valid_request_id
from broker.integrations.github import GitHub, GitHubError, validate_comment, validate_issue

if TYPE_CHECKING:
    from broker.mcp_server import Broker


class GitHubTools(ConnectorTools):
    service = 'github'
    label = 'GitHub'
    error = GitHubError

    def __init__(self, broker: Broker, github: GitHub):
        super().__init__(broker, github)
        self.github = github

    async def create_issue(self, agent: str, *, owner: str, repo: str, title: str,
                           body: str = "", request_id: str, identity_guard=None) -> dict:
        if not valid_request_id(request_id):
            return {"ok": False, "reason": REQUEST_ID_RULE}
        issue = {"owner": owner, "repo": repo, "title": title, "body": body}
        try:
            validate_issue(**issue)
        except GitHubError as exc:
            return {"ok": False, "reason": str(exc)}
        # Older records left out the agent. They still count, so an uncertain issue is never created twice.
        if self.attempt_key(request_id) in self._attempts:
            return {"ok": False, "reason": self.already_attempted("issue")}
        return await self.write_once(
            agent, "github:write", "create_issue", noun="issue", attempt_key=self.attempt_key("issue", agent, request_id),
            review=issue, arguments=issue, guard=self.guard(agent, "github:write", identity_guard),
            denied="Issue creation denied or approval timed out.", failed="GitHub issue creation failed.")

    async def create_comment(self, agent: str, *, owner: str, repo: str, number: int, body: str,
                             request_id: str, identity_guard=None) -> dict:
        if not valid_request_id(request_id):
            return {"ok": False, "reason": REQUEST_ID_RULE}
        comment = {"owner": owner, "repo": repo, "number": number, "body": body}
        try:
            url = validate_comment(**comment)
        except GitHubError as exc:
            return {"ok": False, "reason": str(exc)}
        # Take the guard before reading the account, so a different account cancels the request.
        guard = self.guard(agent, "github:write", identity_guard)
        account = (await asyncio.to_thread(self.github.info)).get("account") or {}
        review = {"comment": {"account": account.get("login"), "owner": owner, "repo": repo, "number": number,
                              "url": url, "body": body}}
        return await self.write_once(
            agent, "github:write", "create_comment", noun="comment",
            attempt_key=self.attempt_key("comment", agent, request_id), review=review, arguments=comment, guard=guard,
            denied="Comment denied or approval timed out.", failed="GitHub comment failed.")


def register_github_tools(mcp: FastMCP, broker: Broker, github: GitHub | None = None, *,
                          tools: GitHubTools | None = None, identity_resolver=None,
                          trusted_agent: str | None = None) -> GitHubTools:
    tools = tools or GitHubTools(broker, github or GitHub(broker.store))
    caller = account_caller(broker, tools, agent_resolver('GitHub', identity_resolver, trusted_agent))

    async def read(agent: str | None, account: str, operation: str, **arguments) -> dict:
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, "github:read", operation, identity_guard=guard, **arguments)

    @mcp.tool(name="github.account")
    async def account(account: str = "", agent: str | None = None) -> dict:
        """Return the authenticated GitHub login and numeric account ID."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, "github:read", "account", identity_guard=guard)

    @mcp.tool(name="github.repos")
    async def repos(per_page: int = 30, page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List a bounded page of repositories visible to the connected account."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, "github:read", "repos", identity_guard=guard,
                                   per_page=per_page, page=page)

    @mcp.tool(name="github.repo")
    async def repo(owner: str, repo: str, account: str = "", agent: str | None = None) -> dict:
        """Read safe metadata for one owner and repository."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, "github:read", "repo", identity_guard=guard,
                                   owner=owner, repo=repo)

    @mcp.tool(name="github.read_file")
    async def read_file(owner: str, repo: str, path: str, ref: str | None = None,
                        account: str = "", agent: str | None = None) -> dict:
        """Read a UTF-8 repository file up to 1 MiB."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, "github:read", "read_file", identity_guard=guard,
                                   owner=owner, repo=repo, path=path, ref=ref)

    @mcp.tool(name="github.issues")
    async def issues(owner: str, repo: str, state: str = "open", limit: int = 30,
                     page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List a bounded page of repository issues."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, "github:read", "issues", identity_guard=guard,
                                   owner=owner, repo=repo, state=state, limit=limit, page=page)

    @mcp.tool(name="github.pulls")
    async def pulls(owner: str, repo: str, state: str = "open", limit: int = 30,
                    page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List a bounded page of pull requests."""
        return await read(agent, account, "pulls", owner=owner, repo=repo, state=state, limit=limit, page=page)

    @mcp.tool(name="github.pull")
    async def pull(owner: str, repo: str, number: int, account: str = "", agent: str | None = None) -> dict:
        """Read one pull request: description, branches, size and whether it can merge."""
        return await read(agent, account, "pull", owner=owner, repo=repo, number=number)

    @mcp.tool(name="github.pull_files")
    async def pull_files(owner: str, repo: str, number: int, limit: int = 30,
                         page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List a pull request's changed files with their diffs, cut at 20,000 characters per file."""
        return await read(agent, account, "pull_files", owner=owner, repo=repo, number=number, limit=limit, page=page)

    @mcp.tool(name="github.pull_reviews")
    async def pull_reviews(owner: str, repo: str, number: int, limit: int = 30,
                           page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List a pull request's reviews. Line comments are in github.pull_review_comments."""
        return await read(agent, account, "pull_reviews", owner=owner, repo=repo, number=number, limit=limit, page=page)

    @mcp.tool(name="github.pull_review_comments")
    async def pull_review_comments(owner: str, repo: str, number: int, limit: int = 30,
                                   page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List review comments left on lines of a pull request."""
        return await read(agent, account, "pull_review_comments", owner=owner, repo=repo, number=number, limit=limit, page=page)

    @mcp.tool(name="github.comments")
    async def comments(owner: str, repo: str, number: int, limit: int = 30,
                       page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List the conversation comments on one issue or pull request, oldest first."""
        return await read(agent, account, "comments", owner=owner, repo=repo, number=number, limit=limit, page=page)

    @mcp.tool(name="github.workflow_runs")
    async def workflow_runs(owner: str, repo: str, commit: str, limit: int = 30,
                            page: int = 1, account: str = "", agent: str | None = None) -> dict:
        """List GitHub Actions runs for one full commit SHA, such as head.sha from github.pull.

        Checks from other services are not included.
        """
        return await read(agent, account, "workflow_runs", owner=owner, repo=repo, commit=commit, limit=limit, page=page)

    @mcp.tool(name="github.create_comment")
    async def create_comment(owner: str, repo: str, number: int, body: str,
                             request_id: str = "", account: str = "", agent: str | None = None) -> dict:
        """Comment on one issue or pull request after explicit operator approval of the frozen text."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.create_comment(resolved, owner=owner, repo=repo, number=number,
                                          body=body, request_id=request_id, identity_guard=guard)

    @mcp.tool(name="github.create_issue")
    async def create_issue(owner: str, repo: str, title: str, body: str = "",
                           request_id: str = "", account: str = "", agent: str | None = None) -> dict:
        """Create one issue after explicit operator approval of the frozen title and body."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.create_issue(resolved, owner=owner, repo=repo, title=title,
                                        body=body, request_id=request_id, identity_guard=guard)

    return tools
