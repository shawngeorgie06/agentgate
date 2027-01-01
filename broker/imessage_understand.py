"""What a text to the assistant asks for: the request, the account it is about, the dates and the search words.

Nothing here reads an account or calls the model.
"""
from __future__ import annotations

import datetime as dt
import re

QUERY_LIMIT = 200
PATH_LIMIT = 500
REF_LIMIT = 255

READ_ACTIONS = frozenset({
    'chat', 'unsupported', 'gmail_unread', 'gmail_search', 'gmail_read',
    'github_repos', 'github_issues', 'github_file', 'calendar_events',
})
ACTIONS = READ_ACTIONS | {'gmail_reply_draft'}
DRAFT_COMMAND = re.compile(r'^(?:(?:please|pls|can\s+you|could\s+you|can\s+u)\s+)*(?:draft|compose|write)\s+(?:me\s+)?'
                           r'(?:an?\s+)?(?:quick\s+|short\s+)?(?:reply|response)\b', re.IGNORECASE)
DRAFT_WORD_LIMIT = 8
DRAFT_CANCEL = re.compile(r'\s*(?:cancel|stop|never\s?mind|nvm|forget\s+it)(?:\s+(?:it|that|this|the\s+draft|draft))?[\s.!]*', re.IGNORECASE)
DRAFT_YES = re.compile(r"\s*(?:yes|yep|yeah|yup|y|ok|okay|correct|right|sure|that\s+one|use\s+it|that's\s+it)[\s.!]*", re.IGNORECASE)
# Wording that starts the reply's content when the model cannot split the request.
SAYING = re.compile(r'\b(?:saying|say|that\s+says|telling|tell\s+(?:them|him|her))\b', re.IGNORECASE)
# A model "content" answer that begins like this describes the email, not the reply.
TOPIC = re.compile(r'\s*(?:regarding|about|concerning|re:|titled|called|with\s+(?:the\s+)?subject|from)\b', re.IGNORECASE)
_WORD = re.compile(r'[^\W_][\w.%+@-]*')
# Words that never identify an email. Everything else the user typed is searched as a keyword.
_FILLER = frozenset("""
a about address all also am an and any are as at be been but by called can concerning could dated did do does draft
compose write reply response respond email emails e-mail mail message messages msg for from get got had has have he
her him his i if im in inbox is it its just last latest like make me most my need needs new newest of on one or
please pls re received receive recent recently regarding sender sent she so some something smt subject that the
their them there they this titled to u up use was we were what which who will with would you your yesterday today
no nope not wrong different other another say saying says tell telling
""".split())

_MONTH = (r'(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?'
          r'|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)')
_MONTHS = {name: number for number, name in enumerate(
    ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), 1)}
_WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
_MONTH_DAY = re.compile(rf'\b{_MONTH}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}})\b)?', re.IGNORECASE)
_DAY_MONTH = re.compile(rf'\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b\.?(?:,?\s+(\d{{4}})\b)?', re.IGNORECASE)
_NUMERIC_DATE = re.compile(r'(?<![\d/])(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?(?![\d/])')
_RELATIVE_DAY = re.compile(r'\b(today|yesterday)\b', re.IGNORECASE)
_WEEKDAY = re.compile(rf'\b(?:on|last|this\s+past)\s+({"|".join(_WEEKDAYS)})\b', re.IGNORECASE)
_WEEK = re.compile(r'\b(this|last)\s+week\b', re.IGNORECASE)
_DATE_PATTERNS = (_MONTH_DAY, _DAY_MONTH, _NUMERIC_DATE, _RELATIVE_DAY, _WEEKDAY, _WEEK)

PLAN_FIELDS = frozenset({'action', 'query', 'message_id', 'owner', 'repo', 'path', 'ref'})

_OWNER = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})')
_REPO = re.compile(r'[A-Za-z0-9._-]{1,100}')
MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
CONTROL = re.compile(r'[\x00-\x1f\x7f]')
# 'approve <code>' or 'deny <code>' typed in the paired self-chat. Shared with the approval reply handler.
APPROVAL_REPLY = re.compile(r'\s*(approve|deny)\s+([0-9a-fA-F]{6})\s*', re.IGNORECASE)
# The answer to a job's question, with the code from the summary.
JOB_ANSWER = re.compile(r'answer ([0-9a-f]{6})(?:(?:[:,]|(?=\s))\s*(.*))?', re.IGNORECASE | re.DOTALL)


# Plans that mean the user moved on to another lookup instead of continuing a pending draft.
_OTHER_LOOKUPS = frozenset({'gmail_unread', 'gmail_read', 'github_repos', 'github_issues', 'github_file',
                            'calendar_events'})
OTHER_REQUESTS = {'email': _OTHER_LOOKUPS, 'confirm': _OTHER_LOOKUPS | {'gmail_search'},
                   'content': _OTHER_LOOKUPS | {'gmail_search'}}
# Texts that address the assistant about the user's own accounts, or about itself, whatever the model plans for
# them. Reply wording speaks to the recipient, so it does not open with a lookup of "my" email or repos.
_ASIDE_LEAD = (r'\s*(?:(?:ok(?:ay)?|actually|never\s?mind|wait|hold on|first|also|and|hey|please)[,.!]?\s+)*'
               r'(?:(?:can|could|would|will) you\s+)?(?:please\s+)?')
_ASIDE_VERB = r'(?:list|show(?: me)?|check|search|read|open|find|get(?! back)|give me|look (?:up|at|in|through)|summari[sz]e|count)'
_ASIDE_MAIL = r'(?:e-?mails?|inbox|mail|gmail|messages)'
_ASIDE_CODE = r'(?:github|repos?|repositor(?:y|ies)|issues|pull requests|prs)'
OTHER_REQUEST = re.compile(_ASIDE_LEAD + '(?:' + '|'.join((
    # "check my unread email", "list my GitHub repos"
    # A verb aimed at one email describes the email to reply to: "find the email from GitHub about my repos".
    rf'{_ASIDE_VERB}\b(?!\s+(?:for\s+)?(?:the|that|this|an?)\s+(?:e-?mail|message|one|thread)\b)[^.!?\n]*\bmy\s+(?:[\w-]+\s+){{0,2}}(?:{_ASIDE_MAIL}|{_ASIDE_CODE})\b',
    # "read the README in owner/repo", "list open issues in owner/repo"
    rf'{_ASIDE_VERB}\b[^.!?\n]*\b(?:readme|issues|repo|repository|file|prs|pull requests)\b[^!?\n]*'
    r'(?<![\w/.-])[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]*[A-Za-z0-9](?![\w/-])',
    rf'(?:how many|what|which)\b[^.!?\n]*\b(?:{_ASIDE_MAIL}|{_ASIDE_CODE})\b[^.!?\n]*'
    r'\b(?:do i (?:have|own)|have i got)\b(?!\s+to\b)',
    rf'how many (?:unread|new)\s+{_ASIDE_MAIL}\b',
    rf'(?:do i have|have i got)\b[^.!?\n]*\b(?:unread|{_ASIDE_MAIL}|repos?|repositories)\b',
    rf'any (?:new|unread)\s+{_ASIDE_MAIL}\b',
    rf'(?:what|which)(?: is|\'s|’s| are)\b[^.!?\n]*\bmy\s+(?:[\w-]+\s+){{0,2}}(?:{_ASIDE_MAIL}|{_ASIDE_CODE})\b',
    r'(?:what can you do(?: for me)?|what are your (?:commands|capabilities)|help)\s*[.!?]*\s*$',
)) + ')', re.IGNORECASE)

# A GitHub read that names what it wants is recognised from the text itself: the on-device model often refuses these
# requests or splits owner/name wrongly. A text that mentions changing anything is left to the model.
# A GitHub read is taken from the user's words only when the whole text is one of these closed forms, so a text that
# also asks for anything else, or merely mentions a slash pair, stays with the model's plan. A file is a README or a
# name with a dot or a slash.
_GH_REPO = r'(?P<owner>(?=[0-9-]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9-]{0,38})/(?P<repo>[A-Za-z0-9._-]{1,100})'
_GH_IN = r'(?:in|from|of|on|for)\s+(?:the\s+|my\s+)?(?:github\s+)?(?:repo(?:sitory)?\s+)?' + _GH_REPO
_GH_SITE = r'(?:\s+on\s+github)?'
_GH_REPOS = r'(?:github\s+)?(?:repos|repositories)'
_GH_VERB = r'(?:list|show(?:\s+me)?|get|give\s+me|check|see|count)'
_GH_NAME = r'(?!github\b)[\w.-]+(?:/[\w.-]+)*'
_GH_PATH = r'(?:the\s+)?(?:(?P<readme>readme)|(?P<path>(?=[\w-]*[./])' + _GH_NAME + r'))(?:\s+file)?'
_GH_REF = r'(?:\s+(?:on|at)\s+(?:the\s+)?(?:branch\s+)?(?P<ref>' + _GH_NAME + r')(?:\s+branch)?)?'


def _github_form(*forms):
    return tuple(re.compile(_ASIDE_LEAD + form + r'\s*', re.IGNORECASE) for form in forms)


_REPOS_ASKED = _github_form(
    _GH_VERB + r'\s+(?:all\s+(?:of\s+)?)?my\s+' + _GH_REPOS + _GH_SITE,
    r'(?:what|which|how\s+many)\s+' + _GH_REPOS + r'\s+do\s+i\s+have' + _GH_SITE,
    r'what\s+are\s+my\s+' + _GH_REPOS, r'(?:my\s+)?' + _GH_REPOS)
_ISSUES = r'(?:(?:the|all|any)\s+)?(?:open\s+)?issues'
_ISSUES_ASKED = _github_form(
    r'(?:' + _GH_VERB + r'|read|look\s+at|any|are\s+there(?:\s+any)?)\s+' + _ISSUES + r'\s+(?:open\s+)?' + _GH_IN + _GH_SITE,
    r'(?:what|which)\s+(?:are\s+)?' + _ISSUES + r'\s+(?:are\s+)?(?:open\s+)?' + _GH_IN + _GH_SITE,
    r'how\s+many\s+(?:open\s+)?issues\s+(?:are\s+)?(?:there\s+)?(?:open\s+)?' + _GH_IN + _GH_SITE)
_FILE_ASKED = _github_form(
    r'(?:read|show(?:\s+me)?|open|get|give\s+me|summari[sz]e|check|see|look\s+at|print|what\s+is\s+in|what[\'’]s\s+in)\s+'
    + _GH_PATH + r'\s+' + _GH_IN + _GH_REF + _GH_SITE,
    r'(?:the\s+)?(?P<readme>readme)(?P<path>)(?:\s+file)?\s+' + _GH_IN + _GH_REF + _GH_SITE,
    r'what\s+does\s+' + _GH_PATH + r'\s+say\s+' + _GH_IN + _GH_REF + _GH_SITE,
    r'what\s+does\s+' + _GH_PATH + r'\s+' + _GH_IN + _GH_REF + r'\s+say' + _GH_SITE)
_REPO_LOCATED = re.compile(r'\b' + _GH_IN + r'(?![\w/-])', re.IGNORECASE)


_UNREAD = r'(?:unread|new)\s+(?:e-?mails?|mail|messages)'
_UNREAD_ASKED = _github_form(
    r'(?:do\s+i\s+have|have\s+i\s+got|are\s+there|is\s+there)\s+(?:any\s+)?' + _UNREAD,
    r'(?:what|which|how\s+(?:many|much))\s+' + _UNREAD + r'\s+(?:do\s+i\s+have|have\s+i\s+got)',
    r'(?:what\s+(?:is|are)|what[\'’]?s|' + _GH_VERB + r'|read|summari[sz]e)\s+my\s+' + _UNREAD,
    r'(?:any\s+|my\s+)?' + _UNREAD)


def plain_plan(prompt):
    """The plan for a text that is exactly a plain question for unread email or GitHub, else None. Needs no model."""
    def planned(action, **fields):
        return {**dict.fromkeys(PLAN_FIELDS - {'action'}, ''), 'action': action, **fields}
    text = _said(prompt)
    def asked(forms):
        return next(filter(None, (form.fullmatch(text) for form in forms)), None)
    if asked(_UNREAD_ASKED):
        return planned('gmail_unread')
    if asked(_REPOS_ASKED):
        return planned('github_repos')
    issues, file = asked(_ISSUES_ASKED), asked(_FILE_ASKED)
    if issues:
        return planned('github_issues', owner=issues['owner'], repo=issues['repo'])
    if file:
        asked = file
        return planned('github_file', owner=asked['owner'], repo=asked['repo'],
                       path='README.md' if asked['readme'] else asked['path'], ref=asked['ref'] or '')
    return None


def _said(prompt):
    return prompt.strip().rstrip('.!?').rstrip()


def github_plan(prompt, plan):
    """The model's plan, with the one repository the text names in place of the model's reading of it."""
    located = _REPO_LOCATED.findall(_said(prompt))
    if plan.get('action') in ('github_issues', 'github_file') and len(located) == 1 and located[0][1].rstrip('.'):
        # The model picked the read; the text says which repository. A sentence's full stop is not part of the name.
        return {**plan, 'owner': located[0][0], 'repo': located[0][1].rstrip('.')}
    return plan


# Calendar reads are recognised only from the user's own words, never planned by the model. Like the GitHub forms, the
# whole text must match, so a text that also asks to change something is left to the model, which refuses it.
_CAL_WHEN = rf'(?:today|tomorrow|this\s+week|next\s+week|{"|".join(_WEEKDAYS)})'
_CAL_DAY = rf'(?:\s+(?:(?:on|for)\s+)?(?P<when>{_CAL_WHEN}))'
_CAL_MINE = r'my\s+(?:google\s+)?(?:calendar|schedule|agenda)'
_CAL_ITEMS = r'(?:events|meetings|appointments)'
_CALENDAR_ASKED = _github_form(
    r'(?:what[\'’]?s|what\s+is)\s+(?:on\s+)?' + _CAL_MINE + r'(?:\s+(?:look|looking)\s+like)?' + _CAL_DAY + '?',
    r'what\s+does\s+' + _CAL_MINE + r'\s+look\s+like' + _CAL_DAY + '?',
    r'(?:what\s+are|' + _GH_VERB + r')\s+my\s+' + _CAL_ITEMS + _CAL_DAY + '?',
    r'(?:' + _GH_VERB + r'|read|look\s+at|open)\s+' + _CAL_MINE + _CAL_DAY + '?',
    r'(?:what|which\s+' + _CAL_ITEMS + r'|what\s+' + _CAL_ITEMS + r'|how\s+many\s+' + _CAL_ITEMS + r')\s+do\s+i\s+have'
    r'(?:\s+(?:on\s+' + _CAL_MINE + r'|scheduled|planned))?' + _CAL_DAY,
    r'do\s+i\s+have\s+(?:anything|any\s+' + _CAL_ITEMS + r')(?:\s+(?:on\s+' + _CAL_MINE + r'|scheduled|planned))?' + _CAL_DAY,
    _CAL_MINE + _CAL_DAY + '?')


def calendar_plan(prompt):
    """A calendar read for a text that is exactly a plain question about the user's own calendar, else None."""
    text = _said(prompt)
    match = next(filter(None, (form.fullmatch(text) for form in _CALENDAR_ASKED)), None)
    if match is None:
        return None
    when = ' '.join((match['when'] or 'today').lower().split())
    if re.search(r'\b(?:meetings|appointments)\b', text, re.IGNORECASE):
        when = 'meetings ' + when
    return {**dict.fromkeys(PLAN_FIELDS, ''), 'action': 'calendar_events', 'query': when}


def calendar_days(when, today):
    """(first day, day after the last) for one of the _CAL_WHEN words. A weekday is the next one, today included."""
    if when == 'this week':  # what is left of it, through Sunday
        return today, today + dt.timedelta(days=7 - today.weekday())
    if when == 'next week':
        monday = today + dt.timedelta(days=7 - today.weekday())
        return monday, monday + dt.timedelta(days=7)
    ahead = {'today': 0, 'tomorrow': 1}.get(when)
    if ahead is None:
        ahead = (_WEEKDAYS.index(when) - today.weekday()) % 7
    return today + dt.timedelta(days=ahead), today + dt.timedelta(days=ahead + 1)


class Malformed(Exception):
    pass


def _field(plan: dict, name: str, *, required: bool = False, limit: int, pattern=None):
    value = plan.get(name, '')
    if not isinstance(value, str):
        raise Malformed(name)
    if value == '':
        if required:
            raise Malformed(name)
        return None
    if len(value) > limit or CONTROL.search(value):
        raise Malformed(name)
    if pattern is not None and not pattern.fullmatch(value):
        raise Malformed(name)
    if value in ('.', '..'):
        raise Malformed(name)
    return value


def _path(value: str) -> str:
    if len(value) > PATH_LIMIT or CONTROL.search(value) or '\\' in value or value.startswith('/'):
        raise Malformed('path')
    if any(part in ('', '.', '..') for part in value.split('/')):
        raise Malformed('path')
    return value


def parse_args(action: str, plan: dict) -> dict:
    if set(plan) - PLAN_FIELDS:
        raise Malformed('unexpected field')
    if action in ('gmail_search', 'gmail_reply_draft'):
        return {'query': _field(plan, 'query', required=True, limit=QUERY_LIMIT)}
    if action == 'calendar_events':
        return {'when': _field(plan, 'query', required=True, limit=20, pattern=re.compile('(?:meetings )?' + _CAL_WHEN))}
    if action == 'gmail_read':
        return {'message_id': _field(plan, 'message_id', required=True, limit=64, pattern=MESSAGE_ID)}
    if action == 'github_issues':
        return {'owner': _field(plan, 'owner', required=True, limit=39, pattern=_OWNER),
                'repo': _field(plan, 'repo', required=True, limit=100, pattern=_REPO)}
    if action == 'github_file':
        path = _field(plan, 'path', required=True, limit=PATH_LIMIT)
        _path(path)
        return {'owner': _field(plan, 'owner', required=True, limit=39, pattern=_OWNER),
                'repo': _field(plan, 'repo', required=True, limit=100, pattern=_REPO),
                'path': path,
                'ref': _field(plan, 'ref', limit=REF_LIMIT)}
    # chat, unsupported, gmail_unread, github_repos: no arguments are used.
    for name in ('query', 'message_id', 'owner', 'repo', 'path', 'ref'):
        _field(plan, name, limit=2000)
    return {}


def _calendar_day(year, month, day, today):
    """The named day. Without a year it is the most recent such day that is not in the future."""
    try:
        if year is not None:
            return dt.date(year, month, day)
        value = dt.date(today.year, month, day)
        return value if value <= today else dt.date(today.year - 1, month, day)
    except ValueError:
        return None


def day_range(text, today):
    """(first day, day after the last) for a date the user named, else None. Explicit dates win over relative ones."""
    for pattern, month_group, day_group in ((_MONTH_DAY, 1, 2), (_DAY_MONTH, 2, 1)):
        match = pattern.search(text)
        if match is not None:
            year = int(match.group(3)) if match.group(3) else None
            day = _calendar_day(year, _MONTHS[match.group(month_group)[:3].lower()], int(match.group(day_group)), today)
            if day is not None:
                return day, day + dt.timedelta(days=1)
    match = _NUMERIC_DATE.search(text)
    if match is not None:
        year = int(match.group(3)) if match.group(3) else None
        if year is not None and year < 100:
            year += 2000
        day = _calendar_day(year, int(match.group(1)), int(match.group(2)), today)
        if day is not None:
            return day, day + dt.timedelta(days=1)
    match = _RELATIVE_DAY.search(text)
    if match is not None:
        day = today if match.group(1).lower() == 'today' else today - dt.timedelta(days=1)
        return day, day + dt.timedelta(days=1)
    match = _WEEKDAY.search(text)
    if match is not None:
        back = (today.weekday() - _WEEKDAYS.index(match.group(1).lower())) % 7 or 7
        day = today - dt.timedelta(days=back)
        return day, day + dt.timedelta(days=1)
    match = _WEEK.search(text)
    if match is not None:
        monday = today - dt.timedelta(days=today.weekday())
        if match.group(1).lower() == 'this':
            return monday, today + dt.timedelta(days=1)
        return monday - dt.timedelta(days=7), monday
    return None


def email_words(text):
    """(keywords, all kept) from the user's own words that identify an email. Never Gmail operators."""
    for pattern in _DATE_PATTERNS:
        text = pattern.sub(' ', text)
    words = []
    for token in _WORD.findall(text):
        word = token.rstrip('.%+@-').lower()
        if len(word) < 2 or word in _FILLER or word in words:
            continue
        words.append(word)
    return words[:DRAFT_WORD_LIMIT], len(words) <= DRAFT_WORD_LIMIT


def day_start(day, zone):
    """Epoch second at which a local day starts. Without a zone, the Mac's zone and its daylight-saving rules."""
    return int(dt.datetime.combine(day, dt.time.min, tzinfo=zone).timestamp())
