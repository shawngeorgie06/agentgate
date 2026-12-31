"""Single-account Gmail API access with encrypted OAuth credentials."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import httplib2
import requests
from google_auth_httplib2 import AuthorizedHttp
from email import policy
from email.errors import CharsetError, InvalidBase64CharactersDefect, InvalidBase64LengthDefect, InvalidBase64PaddingDefect, UndecodableBytesDefect
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Callable

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from broker.credential_store import CredentialStore
from broker.integrations.http_headers import answered, own_auth
from broker.integrations.oauth_logging import quiet_oauth_logs
from broker.integrations.sign_in import SignInState, remembers_refusal, saved_as

INTERNAL_PREFIX = '__agentgate:'
TOKEN_NAME = INTERNAL_PREFIX + 'gmail-oauth'
ACCOUNT_NAME = INTERNAL_PREFIX + 'gmail-account'
SCOPES = [
    'https://www.googleapis.com/auth/gmail.readonly',
    'https://www.googleapis.com/auth/gmail.compose',
]
TOKEN_URI = 'https://oauth2.googleapis.com/token'


class GmailError(Exception):
    """A safe error message that can be returned to an agent."""

    nothing_happened = False  # the service answered that it did not carry out the write


class GmailSetupError(GmailError):
    """A sign-in failure with fixed text the operator can act on."""


def http_error(status: int) -> str:
    """Safe text for an API failure, with the fix for the most common setup mistake."""
    hint = " Check that the Gmail API is enabled for your OAuth client's Google Cloud project." if status == 403 else ''
    return f'Gmail API request failed (HTTP {status}).{hint}'


class ReplyDraftValidationError(GmailError):
    """A safe reply validation failure before any draft creation attempt."""


def connect(client_file: str, store: CredentialStore) -> str:
    # Installed-app flow validates OAuth state and uses PKCE on a loopback callback.
    flow = InstalledAppFlow.from_client_secrets_file(
        client_file, SCOPES, autogenerate_code_verifier=True
    )
    with quiet_oauth_logs():
        credentials = flow.run_local_server(
            host='127.0.0.1', port=0, timeout_seconds=180,
            access_type='offline', prompt='consent',
            authorization_prompt_message='Opening Google sign-in in your browser.',
        )
    if not credentials.refresh_token:
        raise GmailSetupError('Google did not issue offline access; reconnect Gmail.')
    granted = credentials.granted_scopes
    if granted is not None and not set(SCOPES).issubset(granted):
        raise GmailSetupError('Gmail read and compose permissions are both required.')
    service = build('gmail', 'v1', http=AuthorizedHttp(credentials, http=httplib2.Http(timeout=30)), cache_discovery=False)
    try:
        profile = service.users().getProfile(userId='me').execute()
    except HttpError as exc:
        raise GmailSetupError(http_error(exc.resp.status)) from None
    store.store(TOKEN_NAME, credentials.to_json())
    return profile['emailAddress']


def decode_raw(raw: str) -> bytes:
    try:
        return base64.b64decode(raw + '=' * (-len(raw) % 4), altchars=b'-_', validate=True)
    except (ValueError, TypeError) as exc:
        raise GmailError('Gmail returned an invalid message.') from exc


# Printable ASCII except '=', plus space and tab; '=' only as an uppercase escape or a final soft break.
_QP_LINE = re.compile(r'(?:[!-<>-~ \t]|=[0-9A-F]{2})*=?')


def _canonical_transfer_encoding(part) -> bool:
    """True when the raw payload decodes unambiguously, with no bytes a decoder would drop or reinterpret."""
    values = part.get_all('Content-Transfer-Encoding', [])
    if len(values) > 1:
        return False
    encoding = str(values[0]).strip().lower() if values else '7bit'
    payload = part.get_payload(decode=False)
    if encoding in ('7bit', '8bit'):
        return True
    if encoding == 'base64':
        stripped = re.sub(r'[ \t\r\n]', '', payload)
        try:
            return base64.b64encode(base64.b64decode(stripped, validate=True)) == stripped.encode('ascii')
        except ValueError:
            return False
    if encoding == 'quoted-printable':
        lines = payload.replace('\r\n', '\n').split('\n')
        return all(_QP_LINE.fullmatch(line) and not line.endswith((' ', '\t')) for line in lines)
    return False


def _readable(value):
    """Text that can be shown and saved as JSON: raw UTF-8 decoded, bytes that are not text written as \\xNN."""
    if isinstance(value, dict):
        return {key: _readable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_readable(item) for item in value]
    if not isinstance(value, str):
        return value
    try:
        return value.encode('utf-8', 'surrogateescape').decode('utf-8', 'backslashreplace')
    except UnicodeEncodeError:
        return value.encode('utf-8', 'backslashreplace').decode('utf-8')


def _headers(message) -> list:
    # Raw, unfolded values: decoding drops comments that would still be sent.
    return [[name.lower(), re.sub(r'\r?\n(?=[ \t])', '', value)] for name, value in message.raw_items()]


def _is_text(value: str) -> bool:
    try:
        value.encode('utf-8', 'surrogateescape').decode('utf-8')
    except UnicodeError:
        return False
    return True


def _unreadable_words(name: str, value: str) -> bool:
    """A header written in valid UTF-8 whose encoded words still cannot be decoded."""
    header = policy.default.header_factory(name, value.encode('utf-8', 'surrogateescape').decode('utf-8'))
    return any(isinstance(defect, (CharsetError, InvalidBase64CharactersDefect, InvalidBase64LengthDefect,
                                   InvalidBase64PaddingDefect, UndecodableBytesDefect))
               for defect in header.defects)


def _parse(raw: str):
    return BytesParser(policy=policy.default).parsebytes(decode_raw(raw))


def _encoded_message(part) -> bool:
    """A message inside this one that is base64 or similar, so its headers and text cannot be read as they stand."""
    return part.get_content_maintype() == 'message' and any(
        str(value).strip().lower() not in ('7bit', '8bit', 'binary') for value in part.get_all('Content-Transfer-Encoding', []))


def _walk(part):
    yield part
    if part.is_multipart() and not _encoded_message(part):
        for inner in part.get_payload():
            yield from _walk(inner)


def describe_message(raw: str) -> dict:
    message = _parse(raw)
    parts = []
    attachments = []
    forwarded = []
    outside = []
    # A header holding bytes that are not text cannot be shown exactly.
    strict_encoding = all(_is_text(value) for _name, value in message.raw_items())
    for part in _walk(message):
        if part.is_multipart():
            outside.extend(text for text in (part.preamble, part.epilogue) if text and text.strip())
        named = part.get_content_disposition() == 'attachment' or part.get_filename()
        # Containers only hold other parts, except a forwarded message, which has headers of its own.
        if part.is_multipart() and not named and part.get_content_maintype() != 'message':
            continue
        if part.is_multipart() and part.get_content_maintype() == 'message' and not _encoded_message(part):
            forwarded.extend(_headers(inner) for inner in part.get_payload())
        is_text = part.get_content_maintype() == 'text'
        kind = part.get_content_type() + (' (encoded message, contents not shown)' if _encoded_message(part) else '')
        # Mail apps show text in the message even when it has a file name, unless it is marked as an attachment.
        if is_text and (part is message or part.get_content_disposition() != 'attachment'):
            try:
                parts.append({'type': part.get_content_type(), 'content': part.get_content()})
            except (LookupError, UnicodeError):
                if not named:
                    raise GmailError('This message uses an unsupported text encoding.') from None
                kind += ' (unsupported text encoding, contents not shown)'
            strict_encoding = strict_encoding and _canonical_transfer_encoding(part)
        if named or not is_text:
            attachments.append({'filename': part.get_filename(), 'type': kind})
    return _readable({
        'from': message.get_all('From', []),
        'to': message.get_all('To', []),
        'cc': message.get_all('Cc', []),
        'bcc': message.get_all('Bcc', []),
        'reply_to': message.get_all('Reply-To', []),
        'content_type': message.get_content_type(),
        'headers': _headers(message),
        'forwarded': forwarded,
        'outside': outside,
        'subject': message.get('Subject', ''),
        'date': message.get('Date', ''),
        'parts': parts,
        'attachments': attachments,
        'strict_encoding': strict_encoding and not outside,
        'sha256': hashlib.sha256(decode_raw(raw)).hexdigest(),
    })


class Gmail(SignInState):
    def __init__(self, store: CredentialStore, service_factory: Callable | None = None, *, account: str = ''):
        self.store = store
        self.account = account
        self.token_name, self.account_name = saved_as(TOKEN_NAME, account), saved_as(ACCOUNT_NAME, account)
        self._factory = service_factory
        self._lock = threading.RLock()
        self._credentials = None
        self._service = None
        self._suspended = False
        self._connection_generation = 0

    def _get_service(self):
        if self._suspended:
            raise GmailError('Gmail is not connected. Connect it in the AgentGate app.')
        if self._factory is not None:
            return self._factory()
        if self._credentials is None:
            try:
                saved = json.loads(self.store.retrieve(self.token_name))
            except KeyError:
                raise GmailError('Gmail is not connected. Connect it in the AgentGate app.') from None
            self._credentials = Credentials(
                token=saved.get('token'), refresh_token=saved['refresh_token'],
                token_uri=TOKEN_URI, client_id=saved['client_id'],
                client_secret=saved['client_secret'], scopes=SCOPES,
            )
            # Refresh on first use; the stored access token may already have expired.
            self._refresh()
        elif not self._credentials.valid:
            self._refresh()
        if self._service is None:
            self._service = build('gmail', 'v1', http=AuthorizedHttp(self._credentials, http=httplib2.Http(timeout=30)), cache_discovery=False)
        return self._service

    def _refresh(self):
        request = Request()
        def bounded_request(*args, **kwargs):
            kwargs.setdefault('timeout', 30)
            return request(*args, **kwargs)
        self._credentials.refresh(bounded_request)
        # Disconnect can suspend the provider while a network refresh is in flight.
        # Never let that refresh write credentials back after local removal.
        if self._suspended:
            raise GmailError('Gmail is not connected. Connect it in the AgentGate app.')
        self.store.store(self.token_name, self._credentials.to_json())

    @remembers_refusal
    def call(self, operation: str, *, before_dispatch: Callable[[], None] | None = None, **arguments) -> dict:
        # googleapiclient's HTTP transport is not thread-safe; serialize calls.
        with self._lock:
            try:
                if self._suspended:
                    raise GmailError('Gmail is not connected. Connect it in the AgentGate app.')
                service = self._get_service()
                if self._suspended:
                    raise GmailError('Gmail is not connected. Connect it in the AgentGate app.')
                if before_dispatch is not None:
                    before_dispatch()
                if operation in ('send', 'draft', 'reply_draft'):
                    arguments['before_dispatch'] = before_dispatch
                return getattr(self, '_' + operation)(service, **arguments)
            except RefreshError as exc:
                self._credentials = None
                self._service = None
                if exc.retryable:  # Google had a problem of its own, so the sign-in may be fine
                    raise GmailError('Gmail could not be reached. Check your connection.') from None
                raise GmailError('Google authorization needs renewal. Reconnect Gmail.') from None
            except HttpError as exc:
                if exc.resp.status == 401:
                    raise answered(GmailError('Google authorization needs renewal. Reconnect Gmail.'), 401) from None
                raise answered(GmailError(http_error(exc.resp.status)), exc.resp.status) from None
            except (OSError, TimeoutError, TransportError, httplib2.HttpLib2Error, requests.RequestException):
                raise GmailError('Gmail could not be reached. Check your connection.') from None

    def _search(self, service, query: str, limit: int = 20, page_token: str | None = None):
        if not 1 <= limit <= 100:
            raise GmailError('limit must be between 1 and 100.')
        args = {'userId': 'me', 'q': query, 'maxResults': limit}
        if page_token:
            args['pageToken'] = page_token
        return service.users().messages().list(**args).execute()

    def _account(self, service):
        profile = service.users().getProfile(userId='me', fields='emailAddress').execute()
        email = profile.get('emailAddress')
        if not isinstance(email, str) or not email:
            raise GmailError('Gmail did not return an account address.')
        return {'email': email}

    def _read(self, service, message_id: str):
        message = self._described(self._fetch(service, message_id))
        # Agents get these results too. Only a send review needs what hides inside or between the parts.
        del message['forwarded'], message['outside']
        return message

    def _fetch(self, service, message_id: str):
        return service.users().messages().get(userId='me', id=message_id, format='raw').execute()

    @staticmethod
    def _described(result: dict) -> dict:
        return {'id': result['id'], 'thread_id': result.get('threadId'),
                'label_ids': result.get('labelIds', []), **describe_message(result['raw'])}

    def _inbox(self, service, query: str = 'in:inbox', page_token: str | None = None):
        result = self._search(service, query, limit=10, page_token=page_token)
        messages = []
        for item in result.get('messages', []):
            message = self._read(service, item['id'])
            plain = next((p['content'] for p in message['parts'] if p['type'] == 'text/plain'), '')
            messages.append({key: message[key] for key in ('id', 'from', 'subject', 'date')} | {'snippet': plain[:180]})
        return {'messages': messages, 'next_page_token': result.get('nextPageToken')}

    def _drafts(self, service, page_token: str | None = None):
        arguments = {'userId': 'me', 'maxResults': 10}
        if page_token:
            arguments['pageToken'] = page_token
        result = service.users().drafts().list(**arguments).execute()
        drafts = []
        for item in result.get('drafts', []):
            preview = self._snapshot(service, item['id'])['preview']
            drafts.append({'id': item['id'], **preview})
        return {'drafts': drafts, 'next_page_token': result.get('nextPageToken')}

    def _draft(self, service, to: str, subject: str, body: str, cc: str = '', bcc: str = '',
               before_dispatch: Callable[[], None] | None = None, on_dispatch: Callable[[], None] | None = None):
        if not to.strip():
            raise GmailError('A recipient is required.')
        message = EmailMessage()
        try:
            message['To'] = to
            message['Subject'] = subject
            if cc:
                message['Cc'] = cc
            if bcc:
                message['Bcc'] = bcc
        except ValueError:
            raise GmailError('Email headers must not contain newlines.') from None
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
        return self._post(service, 'drafts', {'message': {'raw': raw}}, before_dispatch, on_dispatch)

    def _reply_draft(self, service, message_id: str, body: str, before_dispatch=None, on_dispatch=None):
        from email.utils import getaddresses
        from email.headerregistry import Address
        from email.errors import HeaderParseError
        if not isinstance(body, str) or not body.strip() or len(body) > 1000 or '\x00' in body:
            raise ReplyDraftValidationError('Reply body must contain between 1 and 1000 characters.')
        result = self._fetch(service, message_id)
        source = self._described(result)
        if {'SENT', 'DRAFT'} & set(source['label_ids']):
            raise ReplyDraftValidationError('Choose a received email; sent messages and drafts cannot be reply sources.')
        # The description is made for reading, so anything copied into the reply must be the same in the original.
        originals = _headers(_parse(result['raw']))
        if any(not _is_text(value) or (name in ('message-id', 'references') and not value.isascii())
               or (name in ('from', 'reply-to') and _unreadable_words(name, value))
               for name, value in originals if name in ('from', 'reply-to', 'message-id', 'references')):
            raise ReplyDraftValidationError('The source has sender or thread headers that cannot be copied exactly.')
        recipients = source['reply_to'] or source['from']
        if any(re.search(r'[\x00-\x1f\x7f]', value) for value in recipients):
            raise ReplyDraftValidationError('The source has an unsafe reply address.')
        addresses = getaddresses(recipients)
        if len(addresses) != 1:
            raise ReplyDraftValidationError('The source must have one unambiguous reply address.')
        if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+', addresses[0][1]):
            raise ReplyDraftValidationError('The source has an invalid reply address.')
        try:
            address = Address(addr_spec=addresses[0][1])
            if not address.username or not address.domain:
                raise ValueError()
        except (ValueError, HeaderParseError):
            raise ReplyDraftValidationError('The source has an invalid reply address.') from None
        account = self._account(service)['email']
        if address.addr_spec.casefold() == account.casefold():
            raise ReplyDraftValidationError('The reply address is your own account. Choose a received email from the other person.')
        ids = [value for name, value in source['headers'] if name == 'message-id']
        if len(ids) != 1 or not re.fullmatch(r'<[^<>\s@]+@[^<>\s@]+>', ids[0]):
            raise ReplyDraftValidationError('The source has no unambiguous Message-ID for a threaded reply.')
        thread = source.get('thread_id')
        if not isinstance(thread, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', thread):
            raise ReplyDraftValidationError('The source has no valid thread identifier.')
        subject = str(source['subject'])
        if not subject.lower().startswith('re:'):
            subject = 'Re: ' + subject
        message = EmailMessage()
        try:
            message['To'] = address.addr_spec
            message['Subject'] = subject
            message['In-Reply-To'] = ids[0]
            references = [value for name, value in source['headers'] if name == 'references']
            if len(references) > 1:
                raise ReplyDraftValidationError('The source has ambiguous References headers.')
            previous = references[0].strip() if references else ''
            if previous and not re.fullmatch(r'(?:<[^<>\s@]+@[^<>\s@]+>\s*)+', previous):
                raise ReplyDraftValidationError('The source has invalid References headers.')
            message['References'] = (previous + ' ' + ids[0]).strip()
        except ValueError:
            raise ReplyDraftValidationError('The source has unsafe reply headers.') from None
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
        result = self._post(service, 'drafts', {'message': {'raw': raw, 'threadId': thread}}, before_dispatch, on_dispatch)
        return {'id': result['id'], 'to': address.addr_spec, 'subject': subject}

    def _snapshot(self, service, draft_id: str):
        draft = service.users().drafts().get(userId='me', id=draft_id, format='raw').execute()
        message = draft['message']
        # Snapshot the actual draft before operator review; do not refetch at send time.
        return {'raw': message['raw'], 'threadId': message.get('threadId'),
                'preview': describe_message(message['raw'])}

    def _send(self, service, snapshot: dict, before_dispatch: Callable[[], None] | None = None,
              on_dispatch: Callable[[], None] | None = None):
        payload = {'raw': snapshot['raw']}
        if snapshot.get('threadId'):
            payload['threadId'] = snapshot['threadId']
        # Sending the approved bytes avoids draft edits changing an approved email.
        # Keep the original draft: deleting it could discard concurrent user edits.
        return self._post(service, 'messages/send', payload, before_dispatch, on_dispatch)

    def _post(self, service, path: str, payload: dict, before_dispatch: Callable[[], None] | None,
              on_dispatch: Callable[[], None] | None) -> dict:
        """Send mail or create a draft with one request that is never repeated.

        ``before_dispatch`` may run more than once; ``on_dispatch`` runs once, right before the POST.
        """
        if self._factory is None:
            # Renew immediately before dispatch so an approval wait or near-expiry
            # token does not require retrying a non-idempotent request.
            self._refresh()
        if before_dispatch is not None:
            before_dispatch()
        if on_dispatch is not None:
            on_dispatch()
        if self._factory is not None:
            users = service.users()
            result = (users.messages().send if path == 'messages/send' else users.drafts().create)(userId='me', body=payload).execute()
        else:
            # httplib2 can replay POSTs after response loss. Requests' stock adapter
            # disables retries; disable redirects too, so this dispatch happens once.
            response = requests.post(
                f'https://gmail.googleapis.com/gmail/v1/users/me/{path}',
                headers={'Authorization': f'Bearer {self._credentials.token}'},
                auth=own_auth,
                json=payload, timeout=30, allow_redirects=False,
            )
            if response.status_code == 401:
                raise answered(GmailError('Google authorization needs renewal. Reconnect Gmail.'), 401)
            if response.status_code != 200:
                raise answered(GmailError(http_error(response.status_code)), response.status_code)
            try:
                result = response.json()
            except ValueError:
                raise GmailError('Gmail returned an unexpected response.') from None
        if not isinstance(result, dict) or not isinstance(result.get('id'), str) or not result['id'].strip():
            raise GmailError('Gmail returned an unexpected response.')
        return result
