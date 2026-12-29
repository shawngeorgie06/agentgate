"""Call an API with a stored key, so agents use the key without ever receiving it.

The operator links a stored key to one HTTPS base URL. Agents choose the method,
path, query and JSON body; everything that decides where the key goes, or how it
is sent, comes from the link.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Callable
from urllib.parse import unquote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.utils import requote_uri

from broker.integrations.gmail import INTERNAL_PREFIX
from broker.integrations.http_headers import own_auth
from broker.services import reserved_for_actions

LINKS_NAME = INTERNAL_PREFIX + 'api-links'
WITHHOLD_NAME = INTERNAL_PREFIX + 'api-keys-withheld'
READ_METHODS = ('GET', 'HEAD')
WRITE_METHODS = ('POST', 'PUT', 'PATCH', 'DELETE')
MAX_BODY = 256 * 1024
MAX_RESPONSE = 1024 * 1024
MIN_KEY = 8
_DEADLINE_SECONDS = 180
_CONNECT_TIMEOUT, _READ_TIMEOUT = 10, 120
KEY_CHANGED = 'A different key was stored after this link was made. The operator must save the link again in the app.'
_REMOVED = '[key removed by AgentGate]'
_HOST = re.compile(r'(?!-)[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63})*')
_HEADER_NAME = re.compile(r'[A-Za-z0-9-]{1,64}')
_PATH = re.compile(r"[A-Za-z0-9\-._~!$&'()*+,;=:@%/]*")
_BAD_ESCAPE = re.compile(r'%(?![0-9A-Fa-f]{2})')
# These decide how the request is delivered, or are set by the broker itself.
_RESERVED_HEADERS = {'host', 'content-length', 'content-type', 'transfer-encoding', 'connection', 'upgrade',
                     'te', 'trailer', 'expect', 'cookie', 'accept-encoding', 'proxy-authorization'}
_RETURNED_HEADERS = ('content-type', 'link', 'retry-after')


class KeyWithheld(Exception):
    """Agents may not receive this key."""


class ApiError(Exception):
    """Text that is safe to return to an agent or show to the operator."""

    @property
    def safe_message(self):
        return str(self)


def _header_value(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 1000 and value.isascii() and value.isprintable()


@dataclass(frozen=True)
class ApiLink:
    base_url: str
    header: str = 'Authorization'
    prefix: str = 'Bearer '
    headers: dict[str, str] = field(default_factory=dict)  # sent with every request; not secret
    allow_writes: bool = False
    ask_writes: bool = True

    @classmethod
    def parse(cls, values: object) -> 'ApiLink':
        fields = cls.__dataclass_fields__
        if not isinstance(values, dict) or not set(values) <= set(fields) or 'base_url' not in values:
            raise ApiError('Give the API address, and only the settings AgentGate supports.')
        link = cls(**values)
        if type(link.allow_writes) is not bool or type(link.ask_writes) is not bool:
            raise ApiError('Choose whether the key may make changes and whether to ask first.')
        if not isinstance(link.header, str) or not _HEADER_NAME.fullmatch(link.header) or link.header.lower() in _RESERVED_HEADERS:
            raise ApiError('Enter the name of the header that carries the key, such as Authorization or x-api-key.')
        if not _header_value(link.prefix) or len(link.prefix) > 64:
            raise ApiError('The text before the key must be plain and at most 64 characters.')
        taken = _RESERVED_HEADERS | {link.header.lower()}
        if (not isinstance(link.headers, dict) or len(link.headers) > 10
                or not all(isinstance(name, str) and _HEADER_NAME.fullmatch(name) and name.lower() not in taken
                           and _header_value(value) for name, value in link.headers.items())
                or len({name.lower() for name in link.headers}) != len(link.headers)):
            raise ApiError('Extra headers must be up to 10 plain "Name: value" lines, without the key header, '
                           'Host, Cookie or Content-Type.')
        return cls(**{**asdict(link), 'base_url': cls._base_url(link.base_url)})

    @staticmethod
    def _base_url(value: object) -> str:
        problem = ApiError('The API address must look like https://api.example.com/v1, with no sign-in, "?" or "#".')
        if not isinstance(value, str) or len(value) > 500 or not value.isascii() or not value.isprintable():
            raise problem
        try:
            parts = urlsplit(value.strip())
            port = parts.port
        except ValueError:
            raise problem from None
        host = parts.hostname or ''
        if (parts.scheme != 'https' or not _HOST.fullmatch(host) or '@' in parts.netloc
                or '?' in value or '#' in value):
            raise problem
        path = parts.path.rstrip('/')
        if path:
            # Saved the way it will be sent, so that the two can be compared before dispatch.
            path = requote_uri(check_path(path))
        return f'https://{host}' + (f':{port}' if port not in (None, 443) else '') + path


def check_path(path: object) -> str:
    """Refuse any path that could leave the linked address once servers decode it."""
    if (not isinstance(path, str) or not path.startswith('/') or len(path) > 2048
            or not _PATH.fullmatch(path) or _BAD_ESCAPE.search(path)):
        raise ApiError('path must start with "/" and be a plain URL path; put query values in query.')
    segments = path[1:].split('/')
    for index, segment in enumerate(segments):
        decoded = unquote(segment, errors='replace')
        last = index == len(segments) - 1
        # Some servers ignore what follows ";", so "..;x" also means "..".
        if ((not decoded and not last) or decoded.split(';')[0].strip() in ('.', '..') or any(char in decoded for char in '/\\%')
                or not decoded.isprintable()):
            raise ApiError('path must not contain empty, "." or ".." parts, or encoded slashes.')
    return path


def _check_query(query: object) -> list[tuple[str, str]]:
    problem = ApiError('query must map names to text, numbers, true/false, or lists of these.')
    if query is None:
        return []
    if not isinstance(query, dict) or len(query) > 50:
        raise problem
    pairs = []
    for name, value in query.items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, bool):
                item = 'true' if item else 'false'
            if not isinstance(item, (str, int, float)):
                raise problem
            pairs.append((str(name), str(item)))
    if sum(len(name) + len(item) for name, item in pairs) > 8192:
        raise ApiError('query is too long.')
    return pairs


class ApiLinks:
    """The operator's links, saved in the vault so that editing a file cannot redirect a key."""

    def __init__(self, store):
        self._store = store
        self._lock = threading.RLock()
        try:
            saved = json.loads(store.retrieve(LINKS_NAME))
        except KeyError:
            saved = {}
        except (ValueError, TypeError):
            saved = None
        # Ignoring a damaged record would release keys that agents must not receive.
        try:
            if not isinstance(saved, dict):
                raise ApiError('not a mapping')
            if not all(isinstance(values, dict) for values in saved.values()):
                raise ApiError('not a mapping')
            # Which key each link was made for. The record is encrypted together with the keys themselves.
            self._digests = {name: values.pop('key_digest', None) for name, values in saved.items()}
            self._links = {name: ApiLink.parse(values) for name, values in saved.items()}
        except ApiError:
            raise ValueError('The saved API key links are not readable by this version of AgentGate.') from None

        # Only the entry's presence counts, so a damaged one still withholds.
        self._withhold_all = WITHHOLD_NAME in store.list_names()

    @property
    def withhold_all(self) -> bool:
        """True when no key is ever released to an agent, linked or not."""
        return self._withhold_all

    def set_withhold_all(self, withhold: bool) -> None:
        with self._lock:
            if withhold:
                self._store.store(WITHHOLD_NAME, 'on')
            elif self._withhold_all:
                self._store.delete(WITHHOLD_NAME)
            self._withhold_all = withhold

    def __contains__(self, name: object) -> bool:
        with self._lock:
            return name in self._links

    def get(self, name: str) -> ApiLink | None:
        with self._lock:
            return self._links.get(name)

    def all(self) -> dict[str, ApiLink]:
        with self._lock:
            return dict(sorted(self._links.items()))

    def release(self, name: str) -> str:
        """The key itself, for an approved agent. Checked and read in one step, so no change can slip between."""
        with self._lock:
            if self._withhold_all or name in self._links:
                raise KeyWithheld()
            return self._store.retrieve(name)

    def key_changed(self, name: str) -> bool:
        """True when a different key was stored under this name after it was linked."""
        with self._lock:
            try:
                return name in self._links and self._digests.get(name) != _digest(self._store.retrieve(name))
            except KeyError:
                return False

    def _replace(self, links: dict[str, ApiLink], digests: dict[str, str | None]) -> None:
        self._store.store(LINKS_NAME, json.dumps(
            {name: {**asdict(link), 'key_digest': digests.get(name)} for name, link in links.items()}))
        self._links, self._digests = links, digests

    def save(self, name: object, values: object) -> ApiLink:
        link = ApiLink.parse(values)
        with self._lock:
            if (not isinstance(name, str) or name.startswith(INTERNAL_PREFIX) or reserved_for_actions(name)
                    or name not in self._store.list_names()):
                raise ApiError('Choose a stored API key.')
            key = self._store.retrieve(name)
            if len(key) < MIN_KEY or not _header_value(link.prefix + key):
                raise ApiError('This stored value cannot be sent as an API key.')
            self._replace({**self._links, name: link}, {**self._digests, name: _digest(key)})
            return link

    def remove(self, name: object) -> bool:
        with self._lock:
            if name not in self._links:
                return False
            self._replace({other: link for other, link in self._links.items() if other != name},
                          {other: digest for other, digest in self._digests.items() if other != name})
            return True


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def validate_request(link: ApiLink | None, method: object, path: object, query: object, body: object) -> dict:
    """Return the exact request, or raise before the operator is asked about an impossible one."""
    if link is None:
        raise ApiError('This key is not set up for API requests. The operator can do that in the AgentGate app.')
    method = method.upper() if isinstance(method, str) else method
    if method not in READ_METHODS + WRITE_METHODS:
        raise ApiError('method must be GET, HEAD, POST, PUT, PATCH or DELETE.')
    if method in WRITE_METHODS and not link.allow_writes:
        raise ApiError('The operator allows this key to read only.')
    if method in READ_METHODS and body is not None:
        raise ApiError(f'{method} requests cannot have a body.')
    if body is not None:
        try:
            encoded = json.dumps(body, allow_nan=False)
        except (TypeError, ValueError):
            raise ApiError('body must be JSON data.') from None
        if len(encoded.encode('utf-8')) > MAX_BODY:
            raise ApiError('body must be at most 256 KiB.')
    return {'method': method, 'url': link.base_url + check_path(path), 'query': _check_query(query), 'body': body}


class _KeyRemover:
    """Remove the key from a response, in case the API repeats it back."""

    def __init__(self, key: str):
        forms = {key, base64.b64encode(key.encode()).decode()}
        self._pattern = re.compile('|'.join(map(self._any_escape, sorted(forms, key=len, reverse=True))))

    @staticmethod
    def _any_escape(form: str) -> str:
        """Match ``form`` however a reply escapes it: JSON, JSON inside JSON, or URL encoding."""
        # Each run of backslashes is one bounded repeat, because adjacent repeats could take forever to match.
        slash, pattern, run = r'(?:\\(?:u(?i:005c))?|%(?i:5c))', '', 0
        for char in form:
            if char == '\\':
                run += 1
                continue
            code, most = ord(char), 8 * (run + 1)
            pattern += rf'{slash}{{0,{most}}}(?:{re.escape(char)}|(?<=\\)u(?i:{code:04x})|%(?i:{code:02x}))'
            run = 0
        return pattern + (f'{slash}{{{run},{8 * run}}}' if run else '')

    def text(self, value: str) -> str:
        return self._pattern.sub(_REMOVED, value)

    def json(self, value):
        # Writing the data out again undoes any unusual escaping of the key.
        return json.loads(self.text(json.dumps(value, ensure_ascii=False)))


def _not_json(constant):
    raise ValueError(constant)


class _Adapter(HTTPAdapter):
    """Can be stopped from another thread, because socket timeouts restart with every byte received."""

    def __init__(self):
        super().__init__()
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        self.expired = False

    def get_connection_with_tls_context(self, *args, **kwargs):
        pool = super().get_connection_with_tls_context(*args, **kwargs)
        adapter = self

        class Connection(pool.ConnectionCls):
            def connect(self):
                super().connect()
                with adapter._lock:
                    adapter._sockets.append(self.sock)
                    if adapter.expired:
                        adapter._shut_down()
        pool.ConnectionCls = Connection
        return pool

    def _shut_down(self):
        for sock in self._sockets:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass

    def _expire(self):
        with self._lock:
            self.expired = True
            self._shut_down()

    @contextmanager
    def deadline(self, seconds: float):
        timer = threading.Timer(seconds, self._expire)
        timer.daemon = True
        timer.start()
        try:
            yield
        finally:
            timer.cancel()


class ApiProxy:
    def __init__(self, store, links: ApiLinks):
        self.store = store
        self.links = links

    def call(self, operation: str, *, before_dispatch: Callable[[], None], credential: str, method: str, url: str,
             query: list, body) -> dict:
        link = self.links.get(credential)
        if operation != 'request' or link is None or not url.startswith(link.base_url + '/'):
            raise ApiError('This key is no longer set up for that address.')
        try:
            key = self.store.retrieve(credential)
        except KeyError:
            raise ApiError('This API key is no longer stored.') from None
        if self.links.key_changed(credential):
            raise ApiError(KEY_CHANGED)
        # A new session per call keeps one agent's cookies away from the next.
        with requests.Session() as session:
            headers = {'Accept': 'application/json, text/*;q=0.9, */*;q=0.1', **link.headers, link.header: link.prefix + key}
            try:
                prepared = session.prepare_request(requests.Request(
                    method, url, params=[tuple(pair) for pair in query], headers=headers, json=body, auth=own_auth))
                settings = session.merge_environment_settings(prepared.url, {}, True, None, None)
            except (requests.RequestException, ValueError, UnicodeError):
                raise ApiError('The request could not be built.') from None
            if not prepared.url.startswith(link.base_url + '/'):
                raise ApiError('The request would leave the linked address.')
            before_dispatch()
            adapter = _Adapter()
            session.mount('https://', adapter)
            too_long = ApiError('The API took too long to answer.')
            try:
                # Sent through the adapter because Session.send reads a redirect's whole body, whatever its size.
                # The adapter never retries, and a redirect is not followed: it could carry the key elsewhere.
                with adapter.deadline(_DEADLINE_SECONDS):
                    response = adapter.send(prepared, timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT), **settings)
                    try:
                        content = bytearray()
                        for chunk in response.iter_content(16384):
                            content += chunk
                            if len(content) > MAX_RESPONSE:
                                raise ApiError('The API answered with more than 1 MiB.')
                    finally:
                        response.close()
            except (requests.RequestException, OSError):
                raise too_long if adapter.expired else ApiError(
                    'The API could not be reached or did not answer in time.') from None
            if adapter.expired:  # a reply cut off by the deadline can look complete
                raise too_long
        return self._result(response, bytes(content), _KeyRemover(key))

    @staticmethod
    def _result(response, content: bytes, remover: _KeyRemover) -> dict:
        result = {'status': response.status_code,
                  'headers': {name: remover.text(response.headers[name]) for name in _RETURNED_HEADERS
                              if name in response.headers}}
        if not content:
            return result
        try:
            text = content.decode('utf-8')
        except UnicodeError:
            return {**result, 'note': 'The response is not text, so it is not included.'}
        try:
            return {**result, 'json': remover.json(json.loads(text, parse_constant=_not_json))}
        except (ValueError, RecursionError):
            return {**result, 'text': remover.text(text)}
