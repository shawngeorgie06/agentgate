"""Single-account Google Calendar access with encrypted OAuth credentials."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import threading
from typing import Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httplib2
import requests
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from broker.credential_store import CredentialStore
from broker.integrations.http_headers import answered, own_auth
from broker.integrations.oauth_logging import quiet_oauth_logs
from broker.integrations.sign_in import SignInState, remembers_refusal, saved_as

INTERNAL_PREFIX = '__agentgate:'
TOKEN_NAME = INTERNAL_PREFIX + 'calendar-oauth'
ACCOUNT_NAME = INTERNAL_PREFIX + 'calendar-account'
SCOPES = [
    'https://www.googleapis.com/auth/calendar.readonly',
    'https://www.googleapis.com/auth/calendar.events',
]
TOKEN_URI = 'https://oauth2.googleapis.com/token'
API_BASE = 'https://www.googleapis.com/calendar/v3'
NOT_CONNECTED = 'Google Calendar is not connected. Connect it in the AgentGate app.'

_MAX_EVENT_RANGE = dt.timedelta(days=366)
_MAX_FREEBUSY_RANGE = dt.timedelta(days=62)
_MAX_EVENT_LENGTH = dt.timedelta(days=31)
_DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')
MAX_GUESTS = 20  # few enough to read one by one before approving
# A bare address in plain letters: no name that could mislead, and no letter that only looks like another.
_ADDRESS = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
                      r'@([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?')


class CalendarError(Exception):
    """A safe error message that can be returned to an agent."""

    def __init__(self, message: str, *, nothing_happened: bool = False):
        super().__init__(message)
        self.nothing_happened = nothing_happened  # the service answered that it did not carry out the write

    @property
    def safe_message(self):
        return str(self)


class CalendarSetupError(CalendarError):
    """A sign-in failure with fixed text the operator can act on."""


def http_error(status: int) -> str:
    """Safe text for an API failure, with the fix for the most common setup mistake."""
    hint = (" Check that the Google Calendar API is enabled for your OAuth client's Google Cloud project,"
            ' and that this account can use the calendar.') if status == 403 else ''
    return f'Google Calendar API request failed (HTTP {status}).{hint}'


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
        raise CalendarSetupError('Google did not issue offline access; reconnect Google Calendar.')
    granted = credentials.granted_scopes
    if granted is not None and not set(SCOPES).issubset(granted):
        raise CalendarSetupError('Google Calendar read and event permissions are both required.')
    service = build('calendar', 'v3', http=AuthorizedHttp(credentials, http=httplib2.Http(timeout=30)), cache_discovery=False)
    try:
        primary = service.calendarList().get(calendarId='primary', fields='id').execute()
    except HttpError as exc:
        raise CalendarSetupError(http_error(exc.resp.status)) from None
    store.store(TOKEN_NAME, credentials.to_json())
    return primary['id']


def event_id_for(agent: str, request_id: str) -> str:
    """A deterministic Google event ID, so a repeated insert is rejected by Google rather than duplicated."""
    digest = hashlib.sha256(f'agentgate\0{agent}\0{request_id}'.encode('utf-8')).digest()
    # Base32hex uses 0-9 and a-v, exactly the characters Google allows in event IDs.
    return base64.b32hexencode(digest).decode('ascii').rstrip('=').lower()


def _text(value: object, label: str, *, maximum: int, required: bool = False, single_line: bool = True) -> str:
    if not isinstance(value, str):
        raise CalendarError(f'{label} must be text.')
    if not single_line:
        value = value.replace('\r\n', '\n')  # Windows line endings are ordinary text.
    if len(value) > maximum:
        raise CalendarError(f'{label} must be text of at most {maximum} characters.')
    if single_line and ('\n' in value or '\r' in value):
        raise CalendarError(f'{label} must be a single line.')
    if _CONTROL.search(value):
        raise CalendarError(f'{label} must not contain control characters.')
    if required and not value.strip():
        raise CalendarError(f'{label} is required.')
    return value


def validate_calendar_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256 or not all('!' <= c <= '~' for c in value):
        raise CalendarError('calendar_id must be a calendar ID such as "primary".')
    return value


def _instant(value: object, label: str) -> dt.datetime:
    """An RFC 3339 timestamp with an explicit UTC offset."""
    if not isinstance(value, str) or len(value) > 64:
        raise CalendarError(f'{label} must be an RFC 3339 time with an offset, such as 2026-11-18T09:00:00-05:00.')
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00').replace('z', '+00:00'))
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None or 'T' not in value.upper() or parsed.utcoffset().total_seconds() % 60:
        raise CalendarError(f'{label} must be an RFC 3339 time with an offset, such as 2026-11-18T09:00:00-05:00.')
    return parsed


_RFC3339 = re.compile(r'\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})')


def _valid_interval(row: object) -> bool:
    """A busy interval with two RFC 3339 timestamps, end not before start."""
    if not isinstance(row, dict):
        return False
    start, end = row.get('start'), row.get('end')
    if not all(isinstance(value, str) and _RFC3339.fullmatch(value) for value in (start, end)):
        return False
    try:
        # Sub-microsecond precision is truncated, so equal parses are accepted;
        # only a clearly reversed interval is rejected.
        return _instant(end, 'end') >= _instant(start, 'start')
    except CalendarError:
        return False


def _stamp(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _range(time_min: object, time_max: object, maximum: dt.timedelta) -> tuple[str, str]:
    start, end = _instant(time_min, 'time_min'), _instant(time_max, 'time_max')
    if end <= start:
        raise CalendarError('time_max must be after time_min.')
    if end - start > maximum:
        raise CalendarError(f'The time range must be at most {maximum.days} days.')
    return _stamp(start), _stamp(end)


def _limit(value: object, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise CalendarError(f'limit must be between 1 and {maximum}.')
    return value


def _page_token(value: object) -> str | None:
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > 1024 or any(c.isspace() for c in value):
        raise CalendarError('page_token is invalid.')
    return value


def _times(start: object, end: object, time_zone: object) -> tuple[dict, dict]:
    """Validated start and end, as Google Calendar takes them."""
    time_zone = _text(time_zone, 'time_zone', maximum=64)
    if time_zone:
        try:
            ZoneInfo(time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise CalendarError('time_zone must be an IANA time zone such as America/New_York.') from None
    if not isinstance(start, str) or not isinstance(end, str):
        raise CalendarError('start and end must be text.')
    if _DATE.fullmatch(start) or _DATE.fullmatch(end):
        if not (_DATE.fullmatch(start) and _DATE.fullmatch(end)):
            raise CalendarError('An all-day event needs dates (YYYY-MM-DD) for both start and end.')
        try:
            first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
        except ValueError:
            raise CalendarError('start and end must be valid dates.') from None
        if last <= first:
            raise CalendarError('An all-day event ends on a later date than it starts; the end date is exclusive.')
        if last - first > _MAX_EVENT_LENGTH:
            raise CalendarError('An event can last at most 31 days.')
        start_value, end_value = {'date': start}, {'date': end}
    else:
        first, last = _instant(start, 'start'), _instant(end, 'end')
        if last <= first:
            raise CalendarError('end must be after start.')
        if last - first > _MAX_EVENT_LENGTH:
            raise CalendarError('An event can last at most 31 days.')
        start_value, end_value = {'dateTime': first.isoformat()}, {'dateTime': last.isoformat()}
    if time_zone:
        start_value['timeZone'] = end_value['timeZone'] = time_zone
    return start_value, end_value


def _guests(value: object) -> list[dict]:
    """Each address to invite, once."""
    if not isinstance(value, list) or len(value) > MAX_GUESTS:
        raise CalendarError(f'guests must list at most {MAX_GUESTS} email addresses.')
    for address in value:
        if not isinstance(address, str) or len(address) > 254 or not _ADDRESS.fullmatch(address) or address.index('@') > 64:
            raise CalendarError('Each guest must be a plain email address, such as sam@example.com, without a name.')
    if len({address.lower() for address in value}) != len(value):
        raise CalendarError('guests lists the same address twice.')
    return [{'email': address} for address in value]


def event_body(*, summary: object, start: object, end: object, time_zone: object = '',
               location: object = '', description: object = '', guests: object = None) -> dict:
    """Validate an event request into the exact Google Calendar body that will be approved and inserted."""
    summary = _text(summary, 'summary', maximum=1024, required=True)
    location = _text(location, 'location', maximum=1024)
    description = _text(description, 'description', maximum=8192, single_line=False)
    start_value, end_value = _times(start, end, time_zone)
    # Default calendar reminders can include email notifications; the approved
    # body turns them off so creating an event never sends mail.
    body = {'summary': summary, 'start': start_value, 'end': end_value, 'reminders': {'useDefault': False}}
    if location:
        body['location'] = location
    if description:
        body['description'] = description
    attendees = _guests([] if guests is None else guests)
    if attendees:
        body['attendees'] = attendees
    return body


def event_changes(*, summary: object = None, start: object = None, end: object = None, time_zone: object = '',
                  location: object = None, description: object = None) -> dict:
    """Validate a change into the exact patch that will be approved and sent. None leaves a field as it is."""
    changes: dict = {}
    if summary is not None:
        changes['summary'] = _text(summary, 'summary', maximum=1024, required=True)
    if start or end:
        if not (start and end):
            raise CalendarError('Give both start and end to move an event.')
        # A patch keeps what it does not name, so clear the fields of the other kind of time.
        blank = {'date': None, 'dateTime': None, 'timeZone': None}
        changes['start'], changes['end'] = ({**blank, **value} for value in _times(start, end, time_zone))
    elif time_zone:
        raise CalendarError('time_zone needs a start and an end.')
    if location is not None:
        changes['location'] = _text(location, 'location', maximum=1024)
    if description is not None:
        changes['description'] = _text(description, 'description', maximum=8192, single_line=False)
    if not changes:
        raise CalendarError('Give at least one thing to change.')
    return changes


def validate_event_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{5,1024}', value):
        raise CalendarError('event_id must be an event ID from calendar.events.')
    return value


def _changeable(item: object) -> dict:
    """The event as it is now, in full, or an error when a change could reach other people or more than one date."""
    now = _one_ordinary_event(item)
    attendees, organizer = item.get('attendees') or [], item.get('organizer')
    if (item.get('attendeesOmitted') or not isinstance(attendees, list)
            or any(not isinstance(person, dict) or person.get('self') is not True for person in attendees)
            or (organizer is not None and (not isinstance(organizer, dict) or organizer.get('self') is not True))):
        raise CalendarError('That event involves other people. Change it in Google Calendar.')
    return {'etag': item['etag'], 'event': now}


def _answerable(item: object) -> dict:
    """An invitation as it is now, with the owner's own place on the guest list, or an error if it is not one."""
    now = _one_ordinary_event(item)
    attendees, organizer = item.get('attendees') or [], item.get('organizer')
    mine = [person for person in attendees if isinstance(person, dict) and person.get('self') is True] if isinstance(attendees, list) else []
    if len(mine) != 1 or not isinstance(mine[0].get('email'), str) or not mine[0]['email']:
        raise CalendarError('You are not on the guest list of that event yourself, so there is nothing to answer.')
    if not isinstance(organizer, dict) or organizer.get('self') is True or mine[0].get('organizer') is True:
        raise CalendarError('That is not an invitation from someone else.')
    if item.get('privateCopy'):  # Google passes nothing on from these, so an answer would look given and reach nobody
        raise CalendarError('That is a private copy of the event, so its organizer would not get an answer.')
    if not isinstance(organizer.get('email'), str) or not organizer['email']:
        raise CalendarError('Google Calendar does not say who organizes that event. Answer it in Google Calendar.')
    now['organizer'] = organizer['email']
    if isinstance(organizer.get('displayName'), str) and organizer['displayName']:
        now['organizer_name'] = organizer['displayName']
    if item.get('attendeesOmitted') is not True and item.get('guestsCanSeeOtherGuests') is not False:
        now['guests'] = len(attendees)
    # A list that is sent replaces what was there, so the owner's own entry goes back with everything they can set in it.
    kinds = {'email': str, 'displayName': str, 'optional': bool, 'comment': str, 'additionalGuests': int}
    return {'etag': item['etag'], 'event': now, 'answer': mine[0].get('responseStatus'),
            'attendee': {key: mine[0][key] for key, kind in kinds.items() if isinstance(mine[0].get(key), kind)}}


def _one_ordinary_event(item: object) -> dict:
    """What the owner is shown of one event, or an error when it is not a single ordinary one."""
    event = _event(item)
    if not isinstance(item.get('id'), str) or not isinstance(item.get('etag'), str) or not item['etag'].isascii():
        raise CalendarError('Google Calendar returned an unexpected event.')
    if item.get('status') == 'cancelled':
        raise CalendarError('That event is already cancelled.')
    if item.get('eventType', 'default') != 'default':
        raise CalendarError('AgentGate can only change ordinary events. Change this one in Google Calendar.')
    if item.get('recurrence'):
        raise CalendarError('AgentGate cannot change a whole repeating series. Use the ID of one occurrence.')
    now = {key: event[key] for key in ('summary', 'start', 'end', 'location') if event.get(key)}
    if isinstance(item.get('description'), str) and item['description']:
        now['description'] = item['description']  # in full: it is shown to the owner, never to the agent
    if event.get('end_time_unspecified'):
        now['end_time_unspecified'] = True
    if item.get('recurringEventId'):
        now['one_of_a_series'] = True
    # What else goes with the event, or tells it apart from one that looks the same.
    if item.get('hangoutLink') or item.get('conferenceData'):
        now['video_call'] = True
    files = item.get('attachments')
    if files:
        now['attachments'] = [str(file.get('title') or 'Untitled') if isinstance(file, dict) else 'Untitled'
                              for file in (files if isinstance(files, list) else [files])]
    reminders = item.get('reminders')
    if isinstance(reminders, dict) and reminders.get('overrides'):
        now['own_reminders'] = True
    return now


def _when(value: object) -> dict:
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ('date', 'dateTime', 'timeZone') if isinstance(value.get(key), str)}


def _event(item: object) -> dict:
    if not isinstance(item, dict):
        raise CalendarError('Google Calendar returned an unexpected event.')
    event = {key: item[key] for key in ('id', 'status', 'summary', 'location', 'htmlLink')
             if isinstance(item.get(key), str)}
    if isinstance(item.get('description'), str):
        event['description'] = item['description'][:2000]
    event['start'], event['end'] = _when(item.get('start')), _when(item.get('end'))
    if item.get('endTimeUnspecified') is True:
        event['end_time_unspecified'] = True  # the end above is only a placeholder
    organizer = item.get('organizer')
    if isinstance(organizer, dict) and isinstance(organizer.get('email'), str):
        event['organizer'] = organizer['email']
    if isinstance(item.get('eventType'), str):
        event['event_type'] = item['eventType']
    attendees = item.get('attendees')
    if isinstance(attendees, list):
        mine = next((person for person in attendees if isinstance(person, dict) and person.get('self') is True), {})
        if isinstance(mine.get('responseStatus'), str):
            event['my_response'] = mine['responseStatus']
        event['attendees'] = [
            {key: person[key] for key in ('email', 'responseStatus') if isinstance(person.get(key), str)}
            for person in attendees[:50] if isinstance(person, dict)
        ]
    return event


_EDITED = ('The event was edited after approval was asked for, so nothing was changed. '
           'Ask again with a new request ID.')
_WRITES = ('create_event', 'change_event', 'cancel_event', 'answer_event')
_ONE_EVENT = ('event_details', 'invitation_details', 'change_event', 'cancel_event', 'answer_event')
ANSWERS = ('accepted', 'declined', 'tentative')


class Calendar(SignInState):
    def __init__(self, store: CredentialStore, service_factory: Callable | None = None, session=None, *, account: str = ''):
        self.store = store
        self.account = account
        self.token_name, self.account_name = saved_as(TOKEN_NAME, account), saved_as(ACCOUNT_NAME, account)
        self._factory = service_factory
        self._session = session or requests
        self._lock = threading.RLock()
        self._credentials = None
        self._service = None
        self._suspended = False
        # Advanced under ``_lock`` whenever the connected account may change, so
        # work approved for one account never reaches another.
        self._connection_generation = 0

    def _load_credentials(self):
        try:
            saved = json.loads(self.store.retrieve(self.token_name))
        except KeyError:
            raise CalendarError(NOT_CONNECTED) from None
        self._credentials = Credentials(
            token=saved.get('token'), refresh_token=saved['refresh_token'],
            token_uri=TOKEN_URI, client_id=saved['client_id'],
            client_secret=saved['client_secret'], scopes=SCOPES,
        )
        # Refresh on first use; the stored access token may already have expired.
        self._refresh()

    def _get_service(self):
        if self._suspended:
            raise CalendarError(NOT_CONNECTED)
        if self._factory is not None:
            return self._factory()
        if self._credentials is None:
            self._load_credentials()
        elif not self._credentials.valid:
            self._refresh()
        if self._service is None:
            self._service = build('calendar', 'v3', http=AuthorizedHttp(self._credentials, http=httplib2.Http(timeout=30)), cache_discovery=False)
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
            raise CalendarError(NOT_CONNECTED)
        self.store.store(self.token_name, self._credentials.to_json())

    @remembers_refusal
    def call(self, operation: str, *, before_dispatch: Callable[[], None] | None = None, **arguments):
        # googleapiclient's HTTP transport is not thread-safe; serialize calls.
        with self._lock:
            try:
                if self._suspended:
                    raise CalendarError(NOT_CONNECTED)
                handler = getattr(self, '_' + operation, None) if operation in (
                    'account', 'calendars', 'events', 'freebusy', 'event_details', 'invitation_details', *_WRITES) else None
                if handler is None:
                    raise CalendarError('Unsupported Google Calendar operation.')
                service = self._get_service()
                if self._suspended:
                    raise CalendarError(NOT_CONNECTED)
                if operation in _WRITES:
                    # Validation runs first; the guard runs at the single request.
                    return handler(service, before_dispatch=before_dispatch, **arguments)
                prepared = handler(service, **arguments)
                if before_dispatch is not None:
                    before_dispatch()
                return prepared()
            except RefreshError as exc:
                self._credentials = None
                self._service = None
                if exc.retryable:  # Google had a problem of its own, so the sign-in may be fine
                    raise CalendarError('Google Calendar could not be reached. Check your connection.') from None
                raise CalendarError('Google authorization needs renewal. Reconnect Google Calendar.') from None
            except HttpError as exc:
                status = exc.resp.status
                if status == 401:
                    raise CalendarError('Google authorization needs renewal. Reconnect Google Calendar.') from None
                if status == 404:
                    raise CalendarError(('That event was not found.' if operation in _ONE_EVENT else
                                         'That calendar was not found or is not shared with this account.')) from None
                raise CalendarError(http_error(status)) from None
            except (OSError, TimeoutError, TransportError, httplib2.HttpLib2Error, requests.RequestException):
                raise CalendarError('Google Calendar could not be reached. Check your connection.') from None

    # Each read validates its arguments and returns a thunk; ``call`` checks
    # the captured access guard between validation and the network request.

    def _account(self, service):
        def run():
            result = service.calendarList().get(calendarId='primary', fields='id').execute()
            if not isinstance(result, dict) or not isinstance(result.get('id'), str) or not result['id']:
                raise CalendarError('Google Calendar did not return an account.')
            return {'email': result['id']}
        return run

    def _calendars(self, service, limit: int = 50, page_token: str | None = None):
        arguments = {'maxResults': _limit(limit, 250)}
        token = _page_token(page_token)
        if token:
            arguments['pageToken'] = token

        def run():
            result = service.calendarList().list(**arguments).execute()
            items = result.get('items', []) if isinstance(result, dict) else []
            calendars = []
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get('id'), str):
                    continue
                calendars.append({
                    'id': item['id'],
                    'summary': item.get('summaryOverride') or item.get('summary') or item['id'],
                    'primary': item.get('primary') is True,
                    'access_role': item.get('accessRole'),
                    'time_zone': item.get('timeZone'),
                })
            return {'calendars': calendars, 'next_page_token': result.get('nextPageToken')}
        return run

    def _events(self, service, time_min: str, time_max: str, calendar_id: str = 'primary',
                query: str = '', limit: int = 25, page_token: str | None = None):
        start, end = _range(time_min, time_max, _MAX_EVENT_RANGE)
        arguments = {'calendarId': validate_calendar_id(calendar_id), 'timeMin': start, 'timeMax': end,
                     'singleEvents': True, 'orderBy': 'startTime', 'maxResults': _limit(limit, 100)}
        query = _text(query, 'query', maximum=256)
        if query.strip():
            arguments['q'] = query
        token = _page_token(page_token)
        if token:
            arguments['pageToken'] = token

        def run():
            result = service.events().list(**arguments).execute()
            items = result.get('items') if isinstance(result, dict) else None
            if items is None and isinstance(result, dict) and result.get('kind') == 'calendar#events' and 'items' not in result:
                items = []  # Google's own event list, with nothing in it
            # Leaving out what cannot be read would show a busy time as free.
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise CalendarError('Google Calendar returned an unexpected response.')
            return {'calendar_id': arguments['calendarId'], 'time_zone': result.get('timeZone'),
                    'events': [_event(item) for item in items if item.get('status') != 'cancelled'],
                    'next_page_token': result.get('nextPageToken')}
        return run

    def _freebusy(self, service, time_min: str, time_max: str, calendar_ids: list | None = None):
        start, end = _range(time_min, time_max, _MAX_FREEBUSY_RANGE)
        ids = ['primary'] if calendar_ids is None else calendar_ids
        if not isinstance(ids, list) or not 1 <= len(ids) <= 20:
            raise CalendarError('calendar_ids must list between 1 and 20 calendar IDs.')
        ids = [validate_calendar_id(value) for value in ids]
        body = {'timeMin': start, 'timeMax': end, 'items': [{'id': value} for value in ids]}

        def run():
            result = service.freebusy().query(body=body).execute()
            calendars = result.get('calendars', {}) if isinstance(result, dict) else {}
            busy = {}
            unavailable = 'Free/busy information is not available for this calendar.'
            for value in ids:
                entry = calendars.get(value) if isinstance(calendars, dict) else None
                # A missing or malformed entry (including a group ID, which Google
                # reports under "groups") is unknown, never free.
                rows = entry.get('busy') if isinstance(entry, dict) else None
                # Any malformed interval makes the whole answer unknown; dropping it
                # would show a busy slot as free.
                if (entry.get('errors') if isinstance(entry, dict) else True) or not isinstance(rows, list) or not all(
                        _valid_interval(row) for row in rows):
                    busy[value] = {'busy': [], 'error': unavailable}
                    continue
                busy[value] = {'busy': [{'start': row['start'], 'end': row['end']} for row in rows]}
            return {'time_min': start, 'time_max': end, 'calendars': busy}
        return run

    def _create_event(self, service, *, calendar_id: str, event_id: str, body: dict,
                      before_dispatch: Callable[[], None] | None = None):
        if not isinstance(event_id, str) or not re.fullmatch(r'[0-9a-v]{5,1024}', event_id):
            raise CalendarError('The event ID is invalid.')
        self._renew()
        # Guests were approved as people who get an email. Without one, the event could appear in their calendar unannounced, or never.
        response = self._write('post', calendar_id, '', before_dispatch, json={**body, 'id': event_id},
                               notify='all' if body.get('attendees') else 'none')
        if response.status_code == 409:
            raise CalendarError('An event for this request already exists in Google Calendar.')
        if response.status_code == 404:
            raise answered(CalendarError('That calendar was not found or is not shared with this account.'), 404)
        response = self._written(response)
        event = _event(response)
        organizer = response.get('organizer')
        if isinstance(organizer, dict) and organizer.get('self') is True:
            event.pop('organizer', None)  # the address of the account, which an agent that may only write has not seen
        return event

    def _event_details(self, service, *, calendar_id: str, event_id: str):
        """What the owner sees before a change. Not an agent tool."""
        arguments = {'calendarId': validate_calendar_id(calendar_id), 'eventId': validate_event_id(event_id)}
        return lambda: _changeable(service.events().get(**arguments).execute())

    def _invitation_details(self, service, *, calendar_id: str, event_id: str):
        """What the owner sees before an answer. Not an agent tool."""
        arguments = {'calendarId': validate_calendar_id(calendar_id), 'eventId': validate_event_id(event_id)}
        return lambda: _answerable(service.events().get(**arguments).execute())

    def _change_event(self, service, *, calendar_id: str, event_id: str, etag: str, changes: dict,
                      check_access: Callable[[], None], before_dispatch: Callable[[], None] | None = None):
        self._check_unchanged(service, calendar_id, event_id, etag, check_access)
        response = self._write('patch', calendar_id, event_id, before_dispatch, etag=etag, json=changes)
        self._refuse_if_gone_or_changed(response)
        # Only the ID: the agent may not have permission to read the calendar.
        return {'id': self._written(response)['id'], 'changed': sorted(changes)}

    def _cancel_event(self, service, *, calendar_id: str, event_id: str, etag: str,
                      check_access: Callable[[], None], before_dispatch: Callable[[], None] | None = None):
        self._check_unchanged(service, calendar_id, event_id, etag, check_access)
        response = self._write('delete', calendar_id, event_id, before_dispatch, etag=etag)
        self._refuse_if_gone_or_changed(response)
        if response.status_code not in (200, 204):
            self._written(response)
        return {'id': event_id, 'cancelled': True}

    def _answer_event(self, service, *, calendar_id: str, event_id: str, etag: str, attendee: dict, answer: str,
                      check_access: Callable[[], None], before_dispatch: Callable[[], None] | None = None):
        if answer not in ANSWERS:
            raise CalendarError('The answer must be accepted, declined or tentative.')
        self._check_unchanged(service, calendar_id, event_id, etag, check_access)
        # With attendeesOmitted, Google changes only this guest's answer and leaves the rest of the list alone.
        # An organizer outside Google Calendar hears of the answer by email only, so 'none' would lose it.
        response = self._write('patch', calendar_id, event_id, before_dispatch, etag=etag, notify='externalOnly',
                               json={'attendeesOmitted': True, 'attendees': [{**attendee, 'responseStatus': answer}]})
        self._refuse_if_gone_or_changed(response)
        if _event(self._written(response)).get('my_response') != answer:
            raise CalendarError('Google Calendar did not confirm the answer.')
        return {'id': event_id, 'answer': answer}

    def _check_unchanged(self, service, calendar_id: str, event_id: str, etag: str, check_access: Callable[[], None]):
        """Look again just before sending. Google documents If-Match for deleting, but not for a partial change."""
        self._renew()  # first, so that nothing slow comes between looking and sending
        check_access()
        current = service.events().get(calendarId=validate_calendar_id(calendar_id), eventId=validate_event_id(event_id)).execute()
        if not isinstance(current, dict) or current.get('etag') != etag:
            raise CalendarError(_EDITED, nothing_happened=True)

    @staticmethod
    def _refuse_if_gone_or_changed(response):
        if response.status_code == 412:
            raise CalendarError(_EDITED, nothing_happened=True)
        if response.status_code in (404, 410):
            raise CalendarError('That event no longer exists, so nothing was changed.', nothing_happened=True)

    def _renew(self):
        if self._credentials is None:
            raise CalendarError(NOT_CONNECTED)
        # Renew immediately before dispatch so an approval wait or near-expiry
        # token does not require retrying a write.
        self._refresh()

    def _write(self, method: str, calendar_id: str, event_id: str, before_dispatch, *, etag: str | None = None, json=None,
               notify: str = 'none'):
        """Send one request that changes the calendar, exactly once. ``notify`` says whom Google emails: by default nobody."""
        path = f'{API_BASE}/calendars/{quote(validate_calendar_id(calendar_id), safe="")}/events'
        if event_id:
            path += '/' + quote(validate_event_id(event_id), safe='')
        if before_dispatch is not None:
            before_dispatch()
        if self._suspended:
            raise CalendarError(NOT_CONNECTED)
        headers = {'Authorization': f'Bearer {self._credentials.token}'}
        if etag is not None:
            headers['If-Match'] = etag  # Google refuses if the event is no longer the one that was approved
        # httplib2 can replay a request after response loss. A plain request with
        # redirects disabled is sent once. For a new event, the fixed event ID makes
        # Google reject any duplicate with HTTP 409.
        return getattr(self._session, method)(
            path, params={'sendUpdates': notify}, headers=headers, auth=own_auth,
            **({} if json is None else {'json': json}), timeout=30, allow_redirects=False,
        )

    @staticmethod
    def _written(response) -> dict:
        if response.status_code == 401:
            raise answered(CalendarError('Google authorization needs renewal. Reconnect Google Calendar.'), 401)
        if response.status_code != 200:
            raise answered(CalendarError(http_error(response.status_code)), response.status_code)
        try:
            result = response.json()
        except ValueError:
            raise CalendarError('Google Calendar returned an unexpected response.') from None
        if not isinstance(result, dict) or not isinstance(result.get('id'), str):
            raise CalendarError('Google Calendar returned an unexpected response.')
        return result
