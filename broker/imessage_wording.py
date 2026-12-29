"""Turns what an account answered into lines for a text, and checks the wording of a drafted reply."""
from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from broker.imessage_approval_text import invisible
from broker.imessage_understand import CONTROL, Malformed, day_start

CONTEXT_LIMIT = 6000
BODY_LIMIT = 1200
HTML_SOURCE_LIMIT = 100000


_LINK = re.compile(r'(?:[a-z][a-z0-9+.-]*://|\bwww\.)\S+', re.IGNORECASE)


def day_name(day) -> str:
    return f'{day:%a}, {day:%b} {day.day}'


def _clock_time(moment, zone) -> str:
    text = f'{moment.hour % 12 or 12}:{moment.minute:02d} {"AM" if moment.hour < 12 else "PM"}'
    # When the clocks go back, an hour happens twice; its zone name (EDT or EST) says which one is meant.
    local = moment.replace(tzinfo=zone)
    twice = local.replace(fold=0).timestamp() != local.replace(fold=1).timestamp()
    return f'{text} {moment.tzname()}' if twice else text


def _moment(value):
    """When a timed event starts or ends. Google may give the UTC offset or only name the event's time zone."""
    moment = dt.datetime.fromisoformat(value['dateTime'].replace('Z', '+00:00'))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo(value['timeZone']))
        if moment.utcoffset() != moment.replace(fold=1).utcoffset():
            raise ValueError('a clock change makes this time ambiguous')
    return moment


_EVENT_KINDS = {'workingLocation': 'working location', 'focusTime': 'focus time', 'outOfOffice': 'out of office',
                'birthday': 'birthday', 'fromGmail': 'from Gmail'}
NOT_MEETINGS = frozenset(_EVENT_KINDS)
_EVENT_ANSWERS = {'declined': 'you declined', 'tentative': 'maybe', 'needsAction': 'not answered',
                  'unconfirmed': 'tentative event'}


def event_line(event, first, after_last, zone):
    """(sort key, day, line, event type, declined) for one event in the user's own time zone, or None when it is not on these days."""
    start, end = event.get('start'), event.get('end')
    # Anyone can put an invitation on the calendar, so its title may not carry a link into this chat.
    # Links are looked for after hidden characters are gone, or removing those could put one back together.
    title = one_line(_LINK.sub('(link)', one_line(event.get('summary'), 480)), 120) or '(no title)'
    # What the entry is, or how the user answered it, stands before the title so that no title can imitate it.
    kind = event.get('event_type')
    answer = event.get('my_response')
    if answer not in ('declined', 'needsAction', 'tentative') and event.get('status') == 'tentative':
        answer = 'unconfirmed'  # the event itself, whatever the user answered
    note = ''.join(f' ({label})' for label in (_EVENT_KINDS.get(kind), _EVENT_ANSWERS.get(answer)) if label)
    try:
        if isinstance(start, dict) and isinstance(start.get('date'), str):
            begins, ends = dt.date.fromisoformat(start['date']), dt.date.fromisoformat(end['date'])
            # Google compares all-day events in the calendar's own zone, which can differ from this one.
            if begins >= after_last or max(ends, begins + dt.timedelta(days=1)) <= first:
                return None
            through = f' (through {day_name(ends - dt.timedelta(days=1))})' if (ends - begins).days > 1 else ''
            return (max(begins, first), 0, 0), max(begins, first), f'- All day{through}{note}: {title}', kind, answer == 'declined'
        open_ended = event.get('end_time_unspecified') is True  # Google then sends a placeholder end
        begins, ends = (_moment(value).astimezone(zone) for value in (start, start if open_ended else end))
        opens = day_start(first, zone)
        if begins.date() >= after_last or (ends.timestamp() <= opens and begins.timestamp() < opens):
            return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise Malformed('event') from None
    day = max(begins.date(), first)
    until, since = _clock_time(ends, zone), _clock_time(begins, zone)
    until = until if ends.date() == begins.date() else f'{day_name(ends.date())} {until}'
    since = since if begins.date() == day else f'{day_name(begins.date())} {since}'
    times = f'{since} (no end time)' if open_ended else f'{since} to {until}'
    return (day, 1, begins.timestamp()), day, f'- {times}{note}: {title}', kind, answer == 'declined'


# Words too common to show that a sentence of a generated reply came from the user's request.
_COMMON = frozenset("""
a about also am an and are as at be been being but by can could did do does draft email for from had has have he
her here him his how i id if ill im in into is it its ive just let may me might mine must my no not of on or our
please reply replying said say saying says shall she should so than that the their them then there these they this
those to too us very was we were what when where which who will with would write you your yours
tell telling ask asking know
cannot cant dont doesnt didnt wont wouldnt couldnt shouldnt isnt arent wasnt werent havent hasnt hadnt
""".split())
# A sentence ends at a full stop followed by a capital or digit, so "3 p.m. on Friday" stays whole, or at a blank
# line. A single line break is only wrapping.
_SENTENCE_END = re.compile(r'((?<=[.!?])\s+(?=[^a-z\s])|\s*\n\s*\n\s*)')
_GREETING = re.compile(r'(?:hi|hello|hey|dear)(?:\s+[^\s,.!?]+){0,3}[,.!]?', re.IGNORECASE)
# A sentence that opens with one of these qualifies the sentence before it.
_CONTINUES = re.compile(r'(?:but|and|or|so|unless|however|otherwise|because|if|except|although|though|also)\b',
                        re.IGNORECASE)


def _forms(word) -> set:
    """Spellings shared by the forms of a word, so submit, submitted and submitting have one in common."""
    for suffix, ending in (('ies', 'y'), ('ing', ''), ('ed', ''), ('es', ''), ('s', '')):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            stem = word[:-len(suffix)] + ending
            if len(stem) > 3 and stem[-1] == stem[-2]:
                stem = stem[:-1]
            # Closed, closing and closes come from close, not clos.
            return {stem, stem + 'e'} if suffix in ('ing', 'ed', 'es') else {stem}
    return {word}


def _content_words(text) -> set:
    words = re.findall(r'[^\W_]+', re.sub(r"['’]", '', text.lower()))
    return {form for word in words if word not in _COMMON for form in _forms(word)}


def only_requested(body, said) -> str:
    """`body` without the sentences that carry none of the words in `said`, the reply wording the user gave:
    thanks, closings and offers nobody asked for.

    A sentence made only of common words, such as "I cannot.", cannot be judged and is kept. One that qualifies a
    requested sentence before it is kept with it. A reply that carries none of the user's words anywhere is
    returned whole; the user described the reply instead of wording it.
    """
    asked = _content_words(said)
    pieces = _SENTENCE_END.split(body.strip())
    units = []      # [text, the gap after it, its content words]
    for sentence, gap in zip(pieces[::2], pieces[1::2] + ['']):
        words = _content_words(sentence)
        # Padding is not carried along by a requested sentence that happens to follow it.
        if units and words and units[-1][2] & asked and _CONTINUES.match(sentence):
            units[-1][0] += units[-1][1] + sentence
            units[-1][1] = gap
            units[-1][2] |= words
        else:
            units.append([sentence, gap, words])
    if not any(words & asked for _, _, words in units):
        return body
    return ''.join(text + gap for index, (text, gap, words) in enumerate(units)
                   if not words or words & asked or index == 0 and _GREETING.fullmatch(text)).strip()


class ToolFailed(Exception):
    pass


def plain_text(value, limit: int) -> str:
    if isinstance(value, list):
        value = ', '.join(item for item in value if isinstance(item, str))
    if not isinstance(value, str):
        return ''
    return value[:limit]


class _EmailHTMLText(HTMLParser):
    """Extract readable text locally, without loading links, images, or scripts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.ignored = []

    def handle_starttag(self, tag, attrs):
        if tag == 'body' and self.ignored == ['head']:
            self.ignored.clear()
        if tag in ('head', 'script', 'style', 'template'):
            self.ignored.append(tag)
        elif not self.ignored and tag in ('br', 'p', 'div', 'li', 'tr', 'td', 'th', 'h1', 'h2', 'h3'):
            self.text.append('\n')

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
        elif tag in ('p', 'div', 'li', 'tr', 'td', 'th', 'h1', 'h2', 'h3'):
            self.text.append('\n')

    def handle_data(self, text):
        if not self.ignored:
            self.text.append(text)


def _message_body(data):
    body = data.get('text')
    if isinstance(body, str) and body.strip():
        return body[:HTML_SOURCE_LIMIT], len(body) > HTML_SOURCE_LIMIT
    parts = data.get('parts')
    parts = parts if isinstance(parts, list) else []
    for content_type in ('text/plain', 'text/html'):
        for part in parts:
            if not isinstance(part, dict) or part.get('type') != content_type:
                continue
            content = part.get('content')
            if not isinstance(content, str) or not content.strip():
                continue
            if content_type == 'text/plain':
                return content[:HTML_SOURCE_LIMIT], len(content) > HTML_SOURCE_LIMIT
            parser = _EmailHTMLText()
            parser.feed(content[:HTML_SOURCE_LIMIT])
            parser.close()
            text = ''.join(parser.text)
            if text.strip():
                return text, len(content) > HTML_SOURCE_LIMIT
    return '', False


def message_data(data):
    if not isinstance(data, dict):
        return None
    body, source_truncated = _message_body(data)
    body = ''.join(character for character in body
                   if unicodedata.category(character) != 'Cf' and character != '\u034f')
    lines = [' '.join(CONTROL.sub(' ', line).split()) for line in body.splitlines()]
    body = '\n'.join(line for line in lines if line)
    raw_sender = CONTROL.sub(' ', plain_text(data.get('from'), 200)).strip()
    addresses = getaddresses([raw_sender])
    sender = (', '.join(name or address for name, address in addresses) or raw_sender) if '@' in raw_sender else raw_sender
    source = 'github' if len(addresses) == 1 and addresses[0][1].lower() == 'notifications@github.com' else None
    return {'sender': sender, 'source': source,
            'date': CONTROL.sub(' ', plain_text(data.get('date'), 100)).strip(),
            'subject': CONTROL.sub(' ', plain_text(data.get('subject'), 200)).strip(), 'body': body[:BODY_LIMIT],
            'complete': bool(body) and len(body) <= BODY_LIMIT and not source_truncated}


def email_context(messages, scope):
    """Keep the review envelope valid when escaping consumes the context budget."""
    review = {'kind': 'email_review', 'scope': scope, 'messages': messages}
    while True:
        text = json.dumps(review, ensure_ascii=False)
        if len(text) <= CONTEXT_LIMIT:
            return text
        longest = max(messages, key=lambda message: len(message['body']))
        if not longest['body']:
            raise ToolFailed()
        longest['body'] = longest['body'][:max(0, len(longest['body']) - (len(text) - CONTEXT_LIMIT))]
        longest['complete'] = False


def email_label(message, zone):
    """Sender, subject, and day of an email, for telling the user which one was picked."""
    sender = message['sender'][:80] or 'unknown sender'
    subject = message['subject'][:120] or 'no subject'
    label = f'{sender} — “{subject}”'
    try:
        received = parsedate_to_datetime(message['date'])
        if received.tzinfo is not None:
            received = received.astimezone(zone)
        label += f' ({received.strftime("%b")} {received.day})'
    except (TypeError, ValueError, OverflowError):
        pass
    return label


_JOINERS = frozenset('\u200c\u200d\ufe0e\ufe0f')


def one_line(value, limit: int) -> str:
    """Untrusted text as one sendable line: control characters and line breaks become single spaces, invisible
    formatting such as text-direction overrides is removed, and a cut falls between words with an ellipsis."""
    text = re.sub(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]', ' ', plain_text(value, limit * 4))
    kept = []
    for character in text:
        # Joiners and variation selectors shape emoji and some scripts. After a plain ASCII character they only hide.
        shapes = character in _JOINERS and kept and not kept[-1].isascii()
        if shapes or not invisible(character):
            kept.append(character)
    text = ' '.join(''.join(kept).split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    return (cut.rsplit(' ', 1)[0] if ' ' in cut else cut).rstrip(' ,;:-–—') + '…'
