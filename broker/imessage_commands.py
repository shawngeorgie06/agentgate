"""Commands typed in the paired self-chat, how many are answered, and what the assistant remembers between them."""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections import deque

from broker.imessage_bridge import CUT_MARK, MAX_TEXT_CHARS
from broker.imessage_understand import APPROVAL_REPLY, JOB_ANSWER

HOURLY_WINDOW = dt.timedelta(hours=1)
HOURLY_LIMIT = 30
HOURLY_APPROVALS = 120
CONVERSATION_TURNS = 6
CONVERSATION_LIMIT = 2000
CONVERSATION_TTL = dt.timedelta(minutes=30)
COMMAND_PREFIX = '/agent '
# One text can repeat the prefix on each of its lines; only the first starts the request.
_REPEATED_PREFIX = re.compile(r'\n[ \t]*/agent[ \t]+')


class CommandLimiter:
    """At most ``hourly`` are accepted per hour. Commands wait for each other, so a quick second one needs no limit.

    The first refused one yields 'notify' and later ones 'drop', until one is accepted again.
    """

    def __init__(self, hourly: int = HOURLY_LIMIT):
        self._hourly = hourly
        self._accepted = deque()
        self._noticed = False

    def admit(self, now: dt.datetime) -> str:
        while self._accepted and self._accepted[0] <= now - HOURLY_WINDOW:
            self._accepted.popleft()
        if len(self._accepted) < self._hourly:
            self._accepted.append(now)
            self._noticed = False
            return 'accept'
        if self._noticed:
            return 'drop'
        self._noticed = True
        return 'notify'


def _self_chat_text(event, chat_id):
    """(message_id, rowid, date, text) for plain text I sent in the paired self-chat, else None."""
    if not isinstance(event, dict):
        return None
    if event.get('chat_id') != chat_id or event.get('is_group') is not False or event.get('is_from_me') is not True:
        return None
    text = event.get('text')
    message_id = event.get('guid')
    if not isinstance(text, str) or not isinstance(message_id, str) or not message_id:
        return None
    return message_id, event.get('rowid'), event.get('date'), text


def words_of(text: str) -> str:
    """What a text asks for, without the '/agent' it may start with."""
    return _REPEATED_PREFIX.sub('\n', text[len(COMMAND_PREFIX):]).strip() if text.startswith(COMMAND_PREFIX) else text


def parse_command(event, chat_id):
    """(message_id, rowid, date, request) for a paired-chat '/agent <request>' from me, else None."""
    parsed = _self_chat_text(event, chat_id)
    if parsed is None:
        return None
    message_id, rowid, date, text = parsed
    if not text.startswith(COMMAND_PREFIX):
        return None
    request = words_of(text)
    if not request or APPROVAL_REPLY.fullmatch(request) or JOB_ANSWER.fullmatch(request):
        return None
    return message_id, rowid, date, request


def parse_approval(event, chat_id):
    """(message_id, rowid, date, verb, code) for a paired-chat 'approve|deny <code>' from me, else None."""
    parsed = _self_chat_text(event, chat_id)
    if parsed is None:
        return None
    message_id, rowid, date, text = parsed
    # '/agent approve <code>' is a natural slip after pairing with '/agent pair'; it means the same thing.
    if text.startswith(COMMAND_PREFIX):
        text = text[len(COMMAND_PREFIX):]
    match = APPROVAL_REPLY.fullmatch(text)
    if match is None:
        return None
    return message_id, rowid, date, match.group(1).lower(), match.group(2).lower()


def parse_plain(event, chat_id):
    """(message_id, rowid, date, text) for a paired-chat text from me without the prefix, else None."""
    parsed = _self_chat_text(event, chat_id)
    return None if parsed is None or parsed[3].startswith(COMMAND_PREFIX) else parsed


def parse_answer(event, chat_id):
    """(message_id, rowid, date, code, words) for a paired-chat 'answer <code> <words>' from me, else None."""
    parsed = _self_chat_text(event, chat_id)
    if parsed is None:
        return None
    message_id, rowid, date, text = parsed
    match = JOB_ANSWER.fullmatch(text.removeprefix(COMMAND_PREFIX).strip())
    if match is None:
        return None
    # Of a text that was cut, all of it counts as the answer. That is too long to be saved, and the owner hears so.
    words = text if len(text) == MAX_TEXT_CHARS and text.endswith(CUT_MARK) else (match.group(2) or '').strip()
    return message_id, rowid, date, match.group(1).lower(), words


def visible_text(text: str) -> str:
    """Visible text only: control characters become spaces, invisible format characters are dropped."""
    pieces = []
    for character in text:
        category = unicodedata.category(character)
        if category == 'Cf':
            continue
        pieces.append(' ' if category == 'Cc' else character)
    return ' '.join(''.join(pieces).split())


class RecentIds:
    """Bounded set of request ids, oldest evicted first."""

    def __init__(self, limit):
        self._order = deque()
        self._ids = set()
        self._limit = limit

    def add(self, value):
        if value in self._ids:
            return
        if len(self._order) >= self._limit:
            self._ids.discard(self._order.popleft())
        self._order.append(value)
        self._ids.add(value)

    def __contains__(self, value):
        return value in self._ids


class Conversation:
    """Recent exchanges in the paired chat, so replies can follow the thread. Memory only, never saved."""

    def __init__(self):
        self._turns = []
        self._last = None

    def text(self, now):
        if self._last is None or now - self._last > CONVERSATION_TTL:
            self.clear()
            return ''
        blocks, total = [], 0
        for user, reply in reversed(self._turns):
            block = f'User: {user}\nAgentGate: {reply}'
            total += len(block) + (1 if blocks else 0)
            if total > CONVERSATION_LIMIT:
                break
            blocks.append(block)
        return '\n'.join(reversed(blocks))

    def add(self, user, reply, now):
        self._turns.append((user, reply))
        del self._turns[:-CONVERSATION_TURNS]
        self._last = now

    def clear(self):
        self._turns.clear()
        self._last = None
