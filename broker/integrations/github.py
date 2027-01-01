"""Bounded GitHub REST access with a single locally stored fine-grained token."""
from __future__ import annotations

import base64
import binascii
import json
import re
import threading
from typing import Callable
from urllib.parse import quote

import requests

from broker.credential_store import CredentialDecryptionError, CredentialStore
from broker.integrations.http_headers import answered, own_auth
from broker.integrations.sign_in import SignInState, remembers_refusal, saved_as

INTERNAL_PREFIX = "__agentgate:"
TOKEN_NAME = INTERNAL_PREFIX + "github-token"
ACCOUNT_NAME = INTERNAL_PREFIX + "github-account"
API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
_MAX_FILE_SIZE = 1024 * 1024
_MAX_PATCH = 20_000  # characters of diff per file
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class GitHubError(Exception):
    """Safe, provider-independent error suitable for returning to an agent."""

    @property
    def safe_message(self):
        return str(self)


def _segment(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise GitHubError(f"{label} must be a non-empty path segment.")
    if any(ord(char) < 32 or char in "/\\?#%" for char in value):
        raise GitHubError(f"{label} contains unsupported characters.")
    return quote(value, safe="-._~")


def _page(value: object, label: str, *, maximum: int = 10000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise GitHubError(f"{label} must be between 1 and {maximum}.")
    return value


def _issue_text(title: object, body: object) -> tuple[str, str]:
    if not isinstance(title, str) or not title.strip() or len(title) > 256 or "\n" in title or "\r" in title:
        raise GitHubError("title must be a single non-empty line of at most 256 characters.")
    if not isinstance(body, str) or len(body) > 65536:
        raise GitHubError("body must be text of at most 65536 characters.")
    return title, body


def validate_issue(*, owner: object, repo: object, title: object, body: object) -> None:
    """Reject an impossible issue before the operator is asked to review it."""
    _segment(owner, "owner")
    _segment(repo, "repo")
    _issue_text(title, body)


def _number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**31 - 1:
        raise GitHubError("number must be the positive number of an issue or pull request.")
    return value


def _comment_text(body: object) -> str:
    if not isinstance(body, str) or not body.strip() or len(body) > 65536:
        raise GitHubError("body must be non-empty text of at most 65536 characters.")
    return body


def validate_comment(*, owner: object, repo: object, number: object, body: object) -> str:
    """Reject an impossible comment before review. Returns the address of the issue or pull request."""
    path = f"{_segment(owner, 'owner')}/{_segment(repo, 'repo')}/issues/{_number(number)}"
    _comment_text(body)
    return "https://github.com/" + path


def _account(data: object) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("login"), str) or not data["login"]:
        raise GitHubError("GitHub returned an unexpected account response.")
    account = {"login": data["login"]}
    if isinstance(data.get("id"), int) and not isinstance(data.get("id"), bool):
        account["id"] = data["id"]
    return account


class GitHub(SignInState):
    """Serialize API use; fetch the current encrypted token for every call."""

    def __init__(self, store: CredentialStore, request_session=None, *, account: str = ""):
        self.store = store
        self.account = account
        self.token_name, self.account_name = saved_as(TOKEN_NAME, account), saved_as(ACCOUNT_NAME, account)
        self._session = request_session or requests.Session()
        self._lock = threading.RLock()
        self._suspended = False
        # Advanced under ``_lock`` whenever the stored token changes, so work
        # approved under one token never runs under another.
        self._connection_generation = 0

    def _send(self, method: str, path: str, *, token: str, params=None, json_body=None):
        # URL construction stays inside this fixed allowlist; no response-provided
        # pagination or download URLs are ever followed.
        url = API_BASE + path
        try:
            response = self._session.request(
                method, url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": API_VERSION,
                },
                params=params, json=json_body, auth=own_auth, timeout=30, allow_redirects=False,
            )
        except (requests.RequestException, OSError, TimeoutError):
            raise GitHubError("GitHub could not be reached. Check your connection.") from None
        status = response.status_code
        if status < 200 or status >= 300:
            if status == 401:
                raise answered(GitHubError("GitHub authorization needs renewal. Reconnect GitHub."), 401)
            hint = (" The token may be missing a permission, or GitHub's rate limit was reached."
                    if status == 403 else "")
            raise answered(GitHubError(f"GitHub API request failed (HTTP {status}).{hint}"), status)
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise GitHubError("GitHub returned an unexpected response.") from None
        return data

    def _fetch_account(self, token: str) -> dict:
        return _account(self._send("GET", "/user", token=token))

    def connect(self, token: str) -> dict:
        """Validate staged PAT before atomically replacing local token metadata."""
        if not isinstance(token, str) or not token or len(token) > 4096 or any(c.isspace() for c in token):
            raise GitHubError("Enter a valid GitHub fine-grained personal access token.")
        with self._lock:
            # Explicit candidate is used only for this fixed `/user` request. The old
            # encrypted values remain intact until the validation succeeds.
            account = self._fetch_account(token)
            self.store.update({self.token_name: token,
                               self.account_name: json.dumps(account, separators=(",", ":"))})
            self._connection_generation += 1
            self._suspended = False
            self.refused = False
            return account

    def _note_account(self, account: dict) -> None:
        """Approvals show the saved login, so follow a rename as soon as any call sees it."""
        known = self._saved_account()
        if account == known:
            return
        self.store.store(self.account_name, json.dumps(account, separators=(",", ":")))
        if known is not None and account["login"] != known["login"]:
            self._connection_generation += 1  # a request approved under the old login must not be sent

    def _saved_account(self) -> dict | None:
        try:
            return _account(json.loads(self.store.retrieve(self.account_name)))
        except (KeyError, ValueError, TypeError, GitHubError):
            return None

    def check(self) -> dict:
        """Ask GitHub whether the saved token still works, then return `info`."""
        with self._lock:
            answered = True
            try:
                self.call("account")
            except (GitHubError, CredentialDecryptionError):
                answered = False  # `call` remembers a refusal; anything else says nothing about the token
            info = self.info()
            self.refused = self.refused or info["status"] == "needs_reconnect"
            if not answered and info["status"] == "connected":
                return {**info, "status": "unavailable", "error": "GitHub account status could not be checked."}
            return info

    def info(self) -> dict:
        """Return cached safe account metadata and local connection health."""
        with self._lock:
            if self._suspended:
                return {"service": "github", "status": "disconnected", "account": None}
            try:
                token = self.store.retrieve(self.token_name)
            except KeyError:
                return {"service": "github", "status": "disconnected", "account": None}
            except CredentialDecryptionError:
                return {"service": "github", "status": "unavailable", "account": None,
                        "error": "GitHub account status could not be checked."}
            account = self._saved_account()
            if not token or self.refused or account is None:
                return {"service": "github", "status": "needs_reconnect", "account": account,
                        "error": "GitHub authorization needs renewal. Reconnect GitHub."}
            return {"service": "github", "status": "connected", "account": account}

    def disconnect(self) -> None:
        """Remove the local PAT; GitHub token revocation is not attempted."""
        with self._lock:
            self._suspended = True
            self._connection_generation += 1
            self.store.update({}, delete=(self.token_name, self.account_name))

    @remembers_refusal
    def call(self, operation: str, *, before_dispatch: Callable[[], None] | None = None, **arguments) -> dict | list:
        with self._lock:
            if self._suspended:
                raise GitHubError("GitHub is not connected. Connect GitHub in the operator settings.")
            try:
                token = self.store.retrieve(self.token_name)
            except KeyError:
                raise GitHubError("GitHub is not connected. Connect GitHub in the operator settings.") from None
            if not token:
                raise GitHubError("GitHub is not connected. Connect GitHub in the operator settings.")

            if operation == "account":
                if before_dispatch is not None:
                    before_dispatch()
                account = self._fetch_account(token)
                self._note_account(account)
                return account
            if operation == "repos":
                per_page = arguments.get("per_page", 30)
                if isinstance(per_page, bool) or not isinstance(per_page, int) or not 1 <= per_page <= 100:
                    raise GitHubError("per_page must be between 1 and 100.")
                page = _page(arguments.get("page", 1), "page")
                if before_dispatch is not None:
                    before_dispatch()
                data = self._send("GET", "/user/repos", token=token,
                                  params={"per_page": per_page, "page": page, "sort": "full_name"})
                if not isinstance(data, list):
                    raise GitHubError("GitHub returned an unexpected repository response.")
                return [self._repo(item) for item in data]
            if operation == "repo":
                owner, repo = self._owner_repo(arguments)
                if before_dispatch is not None:
                    before_dispatch()
                data = self._send("GET", f"/repos/{owner}/{repo}", token=token)
                return self._repo(data)
            if operation == "read_file":
                owner, repo = self._owner_repo(arguments)
                path = arguments.get("path")
                if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
                    raise GitHubError("path must be a relative repository file path.")
                parts = path.split("/")
                if any(part in {"", ".", ".."} for part in parts):
                    raise GitHubError("path must not contain traversal segments.")
                encoded = "/".join(quote(part, safe="-._~") for part in parts)
                ref = arguments.get("ref")
                params = None
                if ref is not None:
                    if not isinstance(ref, str) or not ref or len(ref) > 255 or any(ord(c) < 32 for c in ref):
                        raise GitHubError("ref must be a non-empty Git reference.")
                    params = {"ref": ref}
                if before_dispatch is not None:
                    before_dispatch()
                data = self._send("GET", f"/repos/{owner}/{repo}/contents/{encoded}", token=token, params=params)
                if not isinstance(data, dict) or data.get("type") != "file":
                    raise GitHubError("The requested repository path is not a file.")
                size = data.get("size")
                if isinstance(size, bool) or not isinstance(size, int) or size < 0 or size > _MAX_FILE_SIZE:
                    raise GitHubError("The requested file exceeds the 1 MiB text limit.")
                if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
                    raise GitHubError("GitHub returned an unsupported file encoding.")
                try:
                    raw = base64.b64decode("".join(data["content"].split()), validate=True)
                    if len(raw) > _MAX_FILE_SIZE:
                        raise ValueError
                    content = raw.decode("utf-8")
                except (ValueError, UnicodeError, binascii.Error):
                    raise GitHubError("The requested file is not supported UTF-8 text.") from None
                if len(raw) != size:
                    raise GitHubError("GitHub returned an incomplete file.")
                return {"path": path, "ref": ref, "content": content, "size": size}
            if operation == "issues":
                owner, repo = self._owner_repo(arguments)
                state = arguments.get("state", "open")
                if state not in {"open", "closed", "all"}:
                    raise GitHubError("state must be open, closed, or all.")
                per_page = arguments.get("limit", 30)
                if isinstance(per_page, bool) or not isinstance(per_page, int) or not 1 <= per_page <= 100:
                    raise GitHubError("limit must be between 1 and 100.")
                page = _page(arguments.get("page", 1), "page")
                if before_dispatch is not None:
                    before_dispatch()
                data = self._send("GET", f"/repos/{owner}/{repo}/issues", token=token,
                                  params={"state": state, "per_page": per_page, "page": page})
                if not isinstance(data, list):
                    raise GitHubError("GitHub returned an unexpected issue response.")
                return [self._issue(item) for item in data if isinstance(item, dict) and "pull_request" not in item]
            if operation == "create_issue":
                owner, repo = self._owner_repo(arguments)
                title, body = _issue_text(arguments.get("title"), arguments.get("body", ""))
                if before_dispatch is not None:
                    before_dispatch()
                data = self._send("POST", f"/repos/{owner}/{repo}/issues", token=token,
                                  json_body={"title": title, "body": body})
                if not isinstance(data, dict) or not isinstance(data.get("number"), int):
                    raise GitHubError("GitHub returned an unexpected issue response.")
                return {"number": data["number"], "html_url": data.get("html_url")}
            if operation == "pulls":
                state = arguments.get("state", "open")
                if state not in {"open", "closed", "all"}:
                    raise GitHubError("state must be open, closed, or all.")
                return self._list(token, before_dispatch, arguments, "pulls", self._pull, {"state": state})
            if operation == "pull":
                owner, repo = self._owner_repo(arguments)
                number = _number(arguments.get("number"))
                if before_dispatch is not None:
                    before_dispatch()
                return self._pull(self._send("GET", f"/repos/{owner}/{repo}/pulls/{number}", token=token))
            if operation == "pull_files":
                return self._list(token, before_dispatch, arguments,
                                  f"pulls/{_number(arguments.get('number'))}/files", self._file)
            if operation == "pull_reviews":
                return self._list(token, before_dispatch, arguments,
                                  f"pulls/{_number(arguments.get('number'))}/reviews", self._comment)
            if operation == "pull_review_comments":
                return self._list(token, before_dispatch, arguments,
                                  f"pulls/{_number(arguments.get('number'))}/comments", self._comment)
            if operation == "comments":
                return self._list(token, before_dispatch, arguments,
                                  f"issues/{_number(arguments.get('number'))}/comments", self._comment)
            if operation == "workflow_runs":
                commit = arguments.get("commit")
                if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
                    raise GitHubError("commit must be a full commit SHA, such as head.sha from github.pull.")
                return self._list(token, before_dispatch, arguments, "actions/runs", self._run,
                                  {"head_sha": commit}, key="workflow_runs")
            if operation == "create_comment":
                owner, repo = self._owner_repo(arguments)
                number, body = _number(arguments.get("number")), _comment_text(arguments.get("body"))
                if before_dispatch is not None:
                    before_dispatch()
                data = self._send("POST", f"/repos/{owner}/{repo}/issues/{number}/comments", token=token,
                                  json_body={"body": body})
                if not isinstance(data, dict) or not isinstance(data.get("id"), int):
                    raise GitHubError("GitHub returned an unexpected comment response.")
                return {"id": data["id"], "html_url": data.get("html_url")}
            raise GitHubError("Unsupported GitHub operation.")

    def _list(self, token, before_dispatch, arguments, path, shape, params=None, *, key=None) -> list:
        """One bounded page of a repository collection."""
        owner, repo = self._owner_repo(arguments)
        params = {**(params or {}), "per_page": _page(arguments.get("limit", 30), "limit", maximum=100),
                  "page": _page(arguments.get("page", 1), "page")}
        if before_dispatch is not None:
            before_dispatch()
        data = self._send("GET", f"/repos/{owner}/{repo}/{path}", token=token, params=params)
        if key is not None:
            data = data.get(key) if isinstance(data, dict) else None
        if not isinstance(data, list):
            raise GitHubError("GitHub returned an unexpected list response.")
        return [shape(item) for item in data]

    @staticmethod
    def _owner_repo(arguments) -> tuple[str, str]:
        return (_segment(arguments.get("owner"), "owner"), _segment(arguments.get("repo"), "repo"))

    @staticmethod
    def _repo(item: object) -> dict:
        if not isinstance(item, dict):
            raise GitHubError("GitHub returned an unexpected repository response.")
        keys = ("id", "name", "full_name", "private", "description", "html_url", "default_branch", "language", "updated_at")
        return {key: item[key] for key in keys if key in item}

    @staticmethod
    def _issue(item: dict) -> dict:
        keys = ("number", "title", "state", "html_url", "user", "labels", "created_at", "updated_at", "body")
        result = {key: item[key] for key in keys if key in item}
        if isinstance(result.get("user"), dict):
            result["user"] = {key: result["user"][key] for key in ("login", "id") if key in result["user"]}
        if isinstance(result.get("labels"), list):
            result["labels"] = [label.get("name") for label in result["labels"] if isinstance(label, dict) and isinstance(label.get("name"), str)]
        return result

    @staticmethod
    def _picked(item: object, keys: tuple[str, ...]) -> dict:
        """The named fields only, with people reduced to login and ID."""
        if not isinstance(item, dict):
            raise GitHubError("GitHub returned an unexpected response.")
        result = {key: item[key] for key in keys if key in item}
        if isinstance(result.get("user"), dict):
            result["user"] = {key: result["user"][key] for key in ("login", "id") if key in result["user"]}
        return result

    @classmethod
    def _pull(cls, item: object) -> dict:
        result = cls._picked(item, ("number", "title", "state", "draft", "merged", "mergeable", "mergeable_state",
                                    "html_url", "user", "body", "created_at", "updated_at", "merged_at",
                                    "commits", "changed_files", "additions", "deletions"))
        for side in ("head", "base"):
            branch = item.get(side)
            if isinstance(branch, dict):
                result[side] = {key: branch[key] for key in ("label", "ref", "sha") if key in branch}
        return result

    @classmethod
    def _file(cls, item: object) -> dict:
        result = cls._picked(item, ("filename", "previous_filename", "status", "additions", "deletions", "patch"))
        patch = result.get("patch")
        if isinstance(patch, str) and len(patch) > _MAX_PATCH:
            result.update(patch=patch[:_MAX_PATCH], patch_truncated=True)
        elif patch is None:
            # GitHub leaves out binary files and very large diffs.
            result["patch_available"] = False
        return result

    @classmethod
    def _comment(cls, item: object) -> dict:
        return cls._picked(item, ("id", "user", "state", "body", "html_url", "path", "line", "side",
                                  "start_line", "start_side", "original_line", "original_start_line",
                                  "in_reply_to_id", "commit_id", "created_at", "updated_at", "submitted_at"))

    @classmethod
    def _run(cls, item: object) -> dict:
        run = cls._picked(item, ("id", "workflow_id", "name", "event", "status", "conclusion", "run_attempt", "html_url",
                                 "head_branch", "head_sha", "created_at", "updated_at"))
        # Only open ones in this repository; GitHub names none for a closed one or one from a fork.
        pulls = item.get("pull_requests")
        run["pull_requests"] = [pull["number"] for pull in pulls if isinstance(pull, dict) and isinstance(pull.get("number"), int)] \
            if isinstance(pulls, list) else []
        return run
