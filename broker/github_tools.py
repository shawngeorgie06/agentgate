"""Trusted identity, policy, and approval boundary for GitHub MCP tools."""
from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp import FastMCP

from broker.connector import REQUEST_ID_RULE, ConnectorTools, agent_resolver, missing_identity, valid_request_id
from broker.integrations.github import GitHub, GitHubError, validate_issue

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
        return await self.write_once(
            agent, "github:write", "create_issue", noun="issue", attempt_key=self.attempt_key(request_id),
            review=issue, arguments=issue, guard=self.guard(agent, "github:write", identity_guard),
            denied="Issue creation denied or approval timed out.", failed="GitHub issue creation failed.")


def register_github_tools(mcp: FastMCP, broker: Broker, github: GitHub | None = None, *,
                          tools: GitHubTools | None = None, identity_resolver=None,
                          trusted_agent: str | None = None) -> GitHubTools:
    tools = tools or GitHubTools(broker, github or GitHub(broker.store))
    resolve_agent = agent_resolver('GitHub', identity_resolver, trusted_agent)

    @mcp.tool(name="github.account")
    async def account(agent: str | None = None) -> dict:
        """Return the authenticated GitHub login and numeric account ID."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, "github:read", "account", identity_guard=guard)

    @mcp.tool(name="github.repos")
    async def repos(per_page: int = 30, page: int = 1, agent: str | None = None) -> dict:
        """List a bounded page of repositories visible to the connected account."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, "github:read", "repos", identity_guard=guard,
                                   per_page=per_page, page=page)

    @mcp.tool(name="github.repo")
    async def repo(owner: str, repo: str, agent: str | None = None) -> dict:
        """Read safe metadata for one owner and repository."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, "github:read", "repo", identity_guard=guard,
                                   owner=owner, repo=repo)

    @mcp.tool(name="github.read_file")
    async def read_file(owner: str, repo: str, path: str, ref: str | None = None,
                        agent: str | None = None) -> dict:
        """Read a UTF-8 repository file up to 1 MiB."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, "github:read", "read_file", identity_guard=guard,
                                   owner=owner, repo=repo, path=path, ref=ref)

    @mcp.tool(name="github.issues")
    async def issues(owner: str, repo: str, state: str = "open", limit: int = 30,
                     page: int = 1, agent: str | None = None) -> dict:
        """List a bounded page of repository issues."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, "github:read", "issues", identity_guard=guard,
                                   owner=owner, repo=repo, state=state, limit=limit, page=page)

    @mcp.tool(name="github.create_issue")
    async def create_issue(owner: str, repo: str, title: str, body: str = "",
                           request_id: str = "", agent: str | None = None) -> dict:
        """Create one issue after explicit operator approval of the frozen title and body."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.create_issue(resolved, owner=owner, repo=repo, title=title,
                                        body=body, request_id=request_id, identity_guard=guard)

    return tools
