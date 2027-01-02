"""iMessage assistant using policy-checked reads and explicitly requested reply drafts.

A draft request may span several texts: the assistant remembers the email and the wording
gathered so far, in memory only, until the draft is saved, cancelled, or left idle.
"""
from __future__ import annotations

import datetime as dt
import json
import re

from broker.imessage_understand import (
    ACTIONS, APPROVAL_REPLY, CONTROL, DRAFT_CANCEL, DRAFT_COMMAND, DRAFT_YES, JOB_ANSWER, MESSAGE_ID, OTHER_REQUEST,
    OTHER_REQUESTS, PATH_LIMIT, SAYING, TOPIC, Malformed, calendar_days, calendar_plan, day_range, day_start,
    email_words, github_plan, parse_args, plain_plan,
)
from broker.imessage_wording import (
    CONTEXT_LIMIT, NOT_MEETINGS, ToolFailed, day_name, email_context, email_label, event_line, message_data,
    one_line, only_requested, plain_text,
)

PROMPT_LIMIT = 2000
HISTORY_LIMIT = 2000
STYLE_LIMIT = 500
REPLY_LIMIT = 1200
MESSAGE_LIMIT = 3
ISSUE_LIMIT = 10
REPO_LIMIT = 20
EVENT_LIMIT = 20
EVENT_PAGE = 100
EVENT_PAGES = 10
FILE_LIMIT = 4000

DRAFT_TTL = dt.timedelta(minutes=15)
DRAFT_RELAX_STEPS = 3


CAPABILITIES_MESSAGE = ('I can read accounts and draft email replies, such as checking unread email, '
                     'searching email, listing calendar events, or reading GitHub repos, issues, and files. Sending must be initiated and approved in AgentGate.')
MALFORMED_MESSAGE = 'I could not understand that request. Please rephrase it with more detail.'
INACTIVE_MESSAGE = 'This agent identity is inactive, so I can\'t access accounts for this request.'
UNABLE_MESSAGE = 'I was unable to complete that read request, so there is nothing to summarize.'
CALENDAR_FAILED_MESSAGE = ('I could not read your Google calendar, so I can’t say what is on it. Check that Google Calendar is '
                           'connected in AgentGate and that this agent may read it.')
CALENDAR_HISTORY = 'I listed your calendar events.'
MODEL_FAILED_MESSAGE = 'The local model could not complete this request.'
FALLBACK_MESSAGE = 'I could not produce a reply for that request.'
NO_RESULTS = 'No matching items were found.'
DRAFT_START_MESSAGE = 'To create a draft, start with “Draft a reply” and identify the email and what to say.'
DRAFT_ASK_EMAIL = ('Which email should I reply to? Tell me the sender or subject, and a date if it helps. '
                   'Text “cancel” to stop.')
DRAFT_NO_MATCH = ('No matching email found. Tell me the sender or subject, and a date if it helps. '
                  'Text “cancel” to stop.')
DRAFT_OPEN = '\nYour next text continues this draft. Text “cancel” to stop.'
DRAFT_WAITING = '\n\nYour reply draft is still open. Your next text continues it. Text “cancel” to stop.'
DRAFT_CANCELLED = 'Okay, I stopped that draft. Nothing was created.'
DRAFT_UNREADABLE = 'I could not read the email body, so I did not create a draft.'
DRAFT_FAILED = 'I could not prepare the reply. No draft was created. Check read access and try a more specific request.'
DRAFT_TOO_LONG = 'That request is too long to draft from. No draft was created. Start again with “Draft a reply”.'

# Notes handed to the model in place of result data, so it can word the reply itself.
# The fixed messages above are used only when the model cannot answer.
REFUSAL_NOTE = ('AgentGate ran nothing for this request. This iMessage assistant can read accounts and create explicitly requested email reply drafts: '
                'it can check unread Gmail, search and read Gmail messages, list calendar events when asked what is on my calendar today, list GitHub repos, '
                'list open issues, and read repository files. It can draft a reply when the user starts with Draft a reply. It cannot send email, create issues or calendar events, edit, '
                'delete data, or change permissions. Explain the supported capabilities to the user.')
MALFORMED_NOTE = ('AgentGate could not tell exactly what to look up from that request. Ask the user '
                  'for the missing detail, such as what to search for or the repository owner and name.')
FAILURE_NOTE = ('AgentGate tried to look this up but the read did not succeed, so no data was retrieved. '
                'This agent may not have permission for it, or the service may be unavailable.')


class _Inactive(Exception):
    pass


def _bounded(value, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ''


def as_seen(text) -> str:
    """What the assistant sees of a text. A longer one is not cut inside a word, which could make another word of it,
    unless it is all one word."""
    seen = _bounded(text, PROMPT_LIMIT)
    return re.sub(r'(?<=\W)\w+$', '', seen) if seen != text and re.match(r'\w', text[PROMPT_LIMIT:]) else seen


def asks_for_draft(text) -> bool:
    """The one way to tell, for the assistant and for who passes texts to it."""
    return DRAFT_COMMAND.match(as_seen(text).strip()) is not None


def _active(identity_guard) -> bool:
    if not callable(identity_guard):
        return False
    try:
        return bool(identity_guard())
    except Exception:
        return False


class _PendingDraft:
    """One reply draft being gathered over several texts. Memory only, never saved."""

    def __init__(self, agent):
        self.agent = agent
        self.stage = 'email'      # 'email': which email; 'confirm': is this the one; 'content': what to say
        self.content = []         # the user's texts that say what the reply should say
        self.said = []            # only their reply wording, without the part that names the email
        self.days = None
        self.message_id = None
        self.candidate = None
        self.several = False
        self.expires = None


def _listing(header, lines) -> str:
    """A header and as many whole lines as fit in one reply."""
    text = header
    for index, line in enumerate(lines):
        more = '\n…' if index < len(lines) - 1 else ''
        if len(text) + 1 + len(line) + len(more) > REPLY_LIMIT:
            return text + '\n…'
        text += '\n' + line
    return text


def _with_waiting(text) -> str:
    """A reply that also says the draft is still open, cut at a line where possible to stay within one reply."""
    room = REPLY_LIMIT - len(DRAFT_WAITING)
    if len(text) > room:
        cut = text[:room - 2]
        text = (cut.rsplit('\n', 1)[0] if '\n' in cut else cut).rstrip() + '\n…'
    return text + DRAFT_WAITING


def _clean_reply(answer) -> str:
    text = answer.strip()[:REPLY_LIMIT].strip() if isinstance(answer, str) else ''  # what is sent is what is checked
    # A reply sent from the self-chat would read back as the owner's decision or answer, so never send one.
    if not text or text.lower().startswith('/agent') or APPROVAL_REPLY.fullmatch(text) or JOB_ANSWER.fullmatch(text):
        return FALLBACK_MESSAGE
    return text


class MessageAgent:
    def __init__(self, audit, gmail_tools, github_tools, model, clock=None, zone=None, calendar_tools=None):
        self._audit = audit
        self._gmail = gmail_tools
        self._github = github_tools
        self._calendar = calendar_tools
        self._model = model
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        # Days such as "yesterday" are the user's days: this zone, or the Mac's own when None.
        self._zone = zone
        self._draft = None
        # What later turns may see of the last reply instead of its text, or None when they may see the reply.
        self.history_note = None
        # The action being carried out for the current text, or None while that is not known.
        self.doing = None

    def drafting(self) -> bool:
        return self._draft is not None and self._clock() < self._draft.expires

    def forget(self):
        """Drop a draft request that is still being gathered."""
        self._draft = None

    async def reply(self, agent_name: str, identity_guard, prompt: str, history: str = '',
                    style: str = '') -> str:
        self.history_note = self.doing = None
        text, decision, action = await self._run(agent_name, identity_guard, prompt, history, style)
        if action == 'calendar_events' and decision == 'completed':
            self.history_note = CALENDAR_HISTORY  # event titles never reach the model
        if not _active(identity_guard):
            self._draft = None
        if self._audit is not None:
            label = action if action in ACTIONS else 'invalid'
            self._audit.log(agent=agent_name, credential_requested=f'imessage:{label}',
                            policy_matched='message-assistant', decision=decision, mode='message-assistant',
                            token_expiry=None)
        return text

    async def _run(self, agent_name, identity_guard, prompt, history, style):
        # Only a text seen in full can be recognised as exactly one plain request.
        whole = isinstance(prompt, str) and len(prompt) <= PROMPT_LIMIT
        asked = prompt if isinstance(prompt, str) else ''
        prompt = as_seen(asked)
        history = _bounded(history, HISTORY_LIMIT)
        style = _bounded(style, STYLE_LIMIT)
        now = self._clock()
        draft = self._draft
        if draft is not None and (draft.agent != agent_name or now >= draft.expires):
            draft = self._draft = None
        if asks_for_draft(asked):
            if not _active(identity_guard):
                self._draft = None
                return INACTIVE_MESSAGE, 'denied', 'gmail_reply_draft'
            self._draft = _PendingDraft(agent_name)
            self.doing = 'gmail_reply_draft'
            return (*await self._draft_turn(agent_name, identity_guard, prompt, now, asked), 'gmail_reply_draft')
        if draft is not None and DRAFT_CANCEL.fullmatch(asked):
            self._draft = None
            return DRAFT_CANCELLED, 'completed', 'gmail_reply_draft'
        # The user's own words settle a plain question, so it does not wait for the model.
        known = (calendar_plan(prompt) or plain_plan(prompt)) if whole else None
        try:
            plan = known or await self._model.plan(prompt, history)
        except Exception:
            return MODEL_FAILED_MESSAGE, 'failed', None
        if not _active(identity_guard):
            self._draft = None
            return INACTIVE_MESSAGE, 'denied', None
        if not isinstance(plan, dict) or not isinstance(plan.get('action'), str):
            return MALFORMED_MESSAGE, 'denied', None
        plan = known or (github_plan(prompt, plan) if whole else plan)
        action = plan['action']
        # While a draft is being gathered, the next text continues it unless it is clearly another request.
        if draft is not None:
            if action not in OTHER_REQUESTS[draft.stage] and not OTHER_REQUEST.match(prompt):
                self.doing = 'gmail_reply_draft'
                return (*await self._draft_turn(agent_name, identity_guard, prompt, now, asked), 'gmail_reply_draft')
            text, decision, action = await self._answer(agent_name, identity_guard, prompt, history, style, plan)
            # The draft stepped aside for this text, so say that it is still waiting.
            waiting = self._draft is draft and self._clock() < draft.expires and _active(identity_guard)
            return _with_waiting(text) if waiting else text, decision, action
        return await self._answer(agent_name, identity_guard, prompt, history, style, plan)

    async def _answer(self, agent_name, identity_guard, prompt, history, style, plan):
        """Answer a request that is not part of a draft."""
        action = plan['action']
        if action not in ACTIONS:
            return await self._say(prompt, REFUSAL_NOTE, history, style, CAPABILITIES_MESSAGE), 'denied', None
        try:
            args = parse_args(action, plan)
        except Malformed:
            return await self._say(prompt, MALFORMED_NOTE, history, style, MALFORMED_MESSAGE), 'denied', action
        if action == 'gmail_reply_draft':
            # Only the user's own "Draft a reply" text starts a draft; the model's plan never does.
            return DRAFT_START_MESSAGE, 'denied', action
        if action == 'unsupported':
            return await self._say(prompt, REFUSAL_NOTE, history, style, CAPABILITIES_MESSAGE), 'completed', action

        self.doing = action
        try:
            context = await self._gather(action, args, agent_name, identity_guard)
        except _Inactive:
            return INACTIVE_MESSAGE, 'denied', action
        except Exception:
            if not _active(identity_guard):
                return INACTIVE_MESSAGE, 'denied', action
            if action == 'calendar_events':
                # Fixed text: the model could word a failed lookup as a free day.
                return CALENDAR_FAILED_MESSAGE, 'failed', action
            return await self._say(prompt, FAILURE_NOTE, history, style, UNABLE_MESSAGE), 'failed', action

        if not _active(identity_guard):
            return INACTIVE_MESSAGE, 'denied', action
        if action in ('github_repos', 'github_issues', 'calendar_events'):
            # A list is reported as the service returned it; the model would only add commentary.
            return _clean_reply(context), 'completed', action
        try:
            answer = await self._model.answer(prompt, context, history, style)
        except Exception:
            return MODEL_FAILED_MESSAGE, 'failed', action
        return _clean_reply(answer), 'completed', action

    async def _draft_turn(self, agent, guard, prompt, now, asked):
        """Advance the pending draft with one text from the user."""
        draft = self._draft
        draft.expires = now + DRAFT_TTL
        message = None
        try:
            if draft.stage == 'confirm':
                if DRAFT_YES.fullmatch(asked):  # all of it, not only what is seen of it
                    draft.message_id, draft.candidate, draft.stage = draft.candidate, None, 'content'
                else:
                    draft.candidate, draft.stage = None, 'email'
            elif draft.stage == 'content':
                draft.content.append(prompt)
                draft.said.append(prompt)
            if draft.message_id is None:
                # Once the wording is known, a follow-up text can only be naming the email.
                which = prompt if draft.content else await self._split_request(prompt, draft)
                days = day_range(which, now.astimezone(self._zone).date())
                words, complete = email_words(which)
                if not words and days is None:
                    return DRAFT_ASK_EMAIL, 'completed'
                draft.days = days or draft.days
                found = await self._find_email(agent, guard, words, draft.days)
                if found is None:
                    return DRAFT_NO_MATCH, 'completed'
                message_id, exact, draft.several = found
                message = await self._read_email(agent, guard, message_id)
                if message is None:
                    self._draft = None
                    return DRAFT_UNREADABLE, 'failed'
                # A match on only some of the user's words might be a different email.
                if not exact or not complete:
                    draft.candidate, draft.stage = message_id, 'confirm'
                    return (f'I did not find an exact match. Closest: {email_label(message, self._zone)}.\n'
                            'Text “yes” to reply to it, or tell me the sender or subject.'), 'completed'
                draft.message_id, draft.stage = message_id, 'content'
            if message is None:
                message = await self._read_email(agent, guard, draft.message_id)
                if message is None:
                    self._draft = None
                    return DRAFT_UNREADABLE, 'failed'
            if not draft.content:
                several = ' It is the newest of several matches.' if draft.several else ''
                return (f'Replying to {email_label(message, self._zone)}.{several}\n'
                        'What should the reply say? Text “cancel” to stop.'), 'completed'
            body = await self._write_reply(guard, draft, message)
        except _Inactive:
            self._draft = None
            return INACTIVE_MESSAGE, 'denied'
        except Exception:
            self._draft = None
            return DRAFT_FAILED, 'failed'
        if not isinstance(body, str):
            return body
        self._draft = None
        return await self._save_draft(agent, guard, draft, body)

    async def _split_request(self, prompt, draft):
        """Record whether this text says what to reply, and return the part that says which email."""
        said = ''
        try:
            result = await self._model.draft_request(prompt)
            reply = result.get('reply') if isinstance(result, dict) else None
            if isinstance(reply, str) and len(reply) <= 1000 and not TOPIC.match(reply):
                said = reply.strip()
        except Exception:
            pass
        # Wording the user did not type is the model's invention, not something to reply with.
        # The same words earlier in the text describe the email; the wording follows the saying marker.
        marker = SAYING.search(prompt)
        index = prompt.lower().find(said.lower(), marker.end() if marker else 0) if said else -1
        if index < 0:
            if marker is None or not prompt[marker.end():].strip():
                return prompt
            index = marker.start()
        draft.content.append(prompt)
        draft.said.append(prompt[index:])
        return prompt[:index]

    async def _find_email(self, agent, guard, words, days):
        """(message id, exact, several) for the newest matching email, else None.

        The user's keywords must all match first, in the sender or subject before anywhere. If nothing does, trailing keywords and then the date
        are dropped; such a looser match is not exact and needs the user's confirmation.
        """
        attempts = [(words, days)]
        attempts += [(words[:-cut], days) for cut in range(1, DRAFT_RELAX_STEPS + 1) if len(words) > cut]
        if days is not None and words:
            attempts.append((words, None))
        for index, (terms, period) in enumerate(attempts):
            dated = []
            if period is not None:
                first, after_last = (day_start(day, self._zone) for day in period)
                dated = [f'after:{first - 1}', f'before:{after_last}']
            # An email whose sender or subject has the words beats a newer one that only mentions them.
            searches = [[f'{{from:{term} subject:{term}}}' for term in terms], list(terms)] if terms else [[]]
            for parts in searches:
                listing = await self._call(self._gmail, agent, 'gmail:read', 'search', guard,
                                           query=' '.join(parts + dated + ['-in:sent', '-in:drafts']), limit=2)
                matches = listing.get('messages', []) if isinstance(listing, dict) else []
                if not matches:
                    continue
                message_id = matches[0].get('id') if isinstance(matches[0], dict) else None
                if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
                    raise Malformed('message_id')
                several = len(matches) > 1 or bool(listing.get('nextPageToken'))
                # A date alone says when, not which, so it is never an exact match.
                return message_id, index == 0 and bool(words), several
        return None

    async def _read_email(self, agent, guard, message_id):
        source = await self._call(self._gmail, agent, 'gmail:read', 'read', guard, message_id=message_id)
        message = message_data(source)
        return message if message is not None and message['body'] else None

    async def _write_reply(self, guard, draft, message):
        """The reply body, or a (text, decision) answer when no draft should be created yet."""
        prompt = '\n'.join(draft.content)
        context = json.dumps({'kind': 'email_reply_draft', 'email': message}, ensure_ascii=False)
        if len(prompt) > PROMPT_LIMIT:
            self._draft = None
            return DRAFT_TOO_LONG, 'failed'
        if len(context) > CONTEXT_LIMIT:
            self._draft = None
            return 'This email exceeds the drafting context limit. No draft was created.', 'failed'
        result = await self._model.draft_reply(prompt, context)
        if not isinstance(result, dict) or set(result) != {'body', 'clarification'}:
            raise Malformed('draft')
        body, clarification = result['body'], result['clarification']
        if (not isinstance(body, str) or not isinstance(clarification, str)
                or len(body) > 1000 or len(clarification) > 300 or '\x00' in body + clarification
                or bool(body.strip()) == bool(clarification.strip())):
            raise Malformed('draft')
        # The draft stays pending after these two answers, so the user's next text adds the missing detail.
        if clarification.strip():
            return 'No draft created yet. ' + clarification.strip() + DRAFT_OPEN, 'completed'
        body = only_requested(body, '\n'.join(draft.said))
        supplied_numbers = set(re.findall(r'\d+', prompt + '\n' + message['body']))
        if not set(re.findall(r'\d+', body)).issubset(supplied_numbers):
            return ('No draft created yet. Please provide the exact numbers or dates to include; '
                    'the generated reply added details not in your request or the email.' + DRAFT_OPEN), 'completed'
        if not _active(guard):
            raise _Inactive()
        return body

    async def _save_draft(self, agent, guard, draft, body):
        message_id = draft.message_id
        try:
            result = await self._gmail.create_reply_draft(agent, message_id, body.strip(), identity_guard=guard)
        except Exception:
            return 'Draft creation could not be confirmed. Check Gmail Drafts before asking again; nothing was sent.', 'uncertain'
        if isinstance(result, dict) and result.get('code') == 'draft_not_created':
            reason = CONTROL.sub(' ', plain_text(result.get('reason'), 300))
            return 'No draft was created: ' + reason, 'failed'
        if not isinstance(result, dict) or result.get('ok') is not True:
            return 'Draft creation was denied or could not be confirmed. Check draft permissions and Gmail Drafts before asking again. Nothing was sent.', 'uncertain'
        data = result.get('data', {})
        if not isinstance(data, dict) or not isinstance(data.get('id'), str):
            return 'Draft creation could not be confirmed. Check Gmail Drafts before asking again; nothing was sent.', 'uncertain'
        if result.get('access_changed') is True:
            # The draft exists, but Gmail access changed (it may now be a different
            # account), so no details are shown and it must not be created again.
            return ('A draft was created, but Gmail access changed before it could be confirmed. '
                    'Check Gmail Drafts in the account that was connected before asking again; nothing was sent.'), 'completed'
        recipient = CONTROL.sub(' ', plain_text(data.get('to'), 320))
        subject = CONTROL.sub(' ', plain_text(data.get('subject'), 180))
        several = ' It replies to the newest of several matching emails.' if draft.several else ''
        header = f'Draft saved in Gmail, not sent.{several}\nTo: {recipient}\nSubject: {subject}\n\n'
        footer = '\n\nReview in AgentGate → Drafts. Sending requires a separate request and explicit approval in AgentGate.'
        available = REPLY_LIMIT - len(header) - len(footer)
        preview = body.strip()
        if len(preview) > available:
            preview = preview[:available - 1] + '…'
        return header + preview + footer, 'completed'

    async def _say(self, prompt, note, history, style, fallback):
        """Let the model word a reply from a fixed AgentGate note; use the fixed text if it can't."""
        try:
            answer = await self._model.answer(prompt, f'AgentGate note: {note}', history, style)
        except Exception:
            return fallback
        text = _clean_reply(answer)
        return fallback if text == FALLBACK_MESSAGE else text

    async def _gather(self, action, args, agent_name, guard) -> str:
        if action == 'chat':
            return ''
        if action in ('gmail_unread', 'gmail_search'):
            query = 'is:unread' if action == 'gmail_unread' else args['query']
            listing = await self._call(self._gmail, agent_name, 'gmail:read', 'search', guard,
                                       query=query, limit=MESSAGE_LIMIT)
            messages = listing.get('messages') if isinstance(listing, dict) else None
            ids = [m.get('id') for m in (messages or []) if isinstance(m, dict)][:MESSAGE_LIMIT]
            blocks = []
            for message_id in ids:
                if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
                    continue
                data = await self._call(self._gmail, agent_name, 'gmail:read', 'read', guard,
                                        message_id=message_id)
                message = message_data(data)
                if message is not None:
                    blocks.append(message)
            if not blocks:
                return NO_RESULTS
            noun = 'message' if len(blocks) == 1 else 'messages'
            scope = f'unread {noun}' if action == 'gmail_unread' else f'matching {noun}'
            coverage = f'Checked {len(blocks)} {scope} from the first search page, not the entire inbox.'
            return email_context(blocks, coverage)
        if action == 'gmail_read':
            data = await self._call(self._gmail, agent_name, 'gmail:read', 'read', guard,
                                    message_id=args['message_id'])
            message = message_data(data)
            return email_context([message], 'Checked 1 requested email.') if message is not None else NO_RESULTS
        if action == 'github_repos':
            data = await self._call(self._github, agent_name, 'github:read', 'repos', guard,
                                    per_page=REPO_LIMIT, page=1)
            lines = []
            for repo in (data if isinstance(data, list) else [])[:REPO_LIMIT]:
                if isinstance(repo, dict):
                    about = one_line(repo.get('description'), 120)
                    lines.append(f'- {one_line(repo.get("full_name"), 200)}' + (f': {about}' if about else ''))
            if not lines:
                return 'I found no GitHub repositories for this account.'
            count = f'first {len(lines)}' if len(lines) == REPO_LIMIT else str(len(lines))
            return _listing(f'Your GitHub repositories ({count}):', lines)
        if action == 'github_issues':
            data = await self._call(self._github, agent_name, 'github:read', 'issues', guard,
                                    owner=args['owner'], repo=args['repo'], state='open',
                                    limit=ISSUE_LIMIT, page=1)
            lines = []
            for issue in (data if isinstance(data, list) else [])[:ISSUE_LIMIT]:
                if isinstance(issue, dict):
                    number = issue.get('number') if isinstance(issue.get('number'), int) else ''
                    lines.append(f'- #{number} {one_line(issue.get("title"), 200)}')
            name = f'{args["owner"]}/{args["repo"]}'
            if not lines:
                return f'There are no open issues in {name}.'
            count = f'first {len(lines)}' if len(lines) == ISSUE_LIMIT else str(len(lines))
            return _listing(f'Open issues in {name} ({count}):', lines)
        if action == 'calendar_events':
            return await self._events(args['when'], agent_name, guard)
        # github_file
        data = await self._call(self._github, agent_name, 'github:read', 'read_file', guard,
                                owner=args['owner'], repo=args['repo'], path=args['path'],
                                ref=args['ref'])
        if not isinstance(data, dict):
            return NO_RESULTS
        return (f'Path: {plain_text(data.get("path"), PATH_LIMIT)}\n'
                f'Content: {plain_text(data.get("content"), FILE_LIMIT)}')[:CONTEXT_LIMIT]

    async def _events(self, when, agent_name, guard) -> str:
        meetings, when = when.startswith('meetings '), when.removeprefix('meetings ')
        first, after_last = calendar_days(when, self._clock().astimezone(self._zone).date())
        time_min, time_max = (dt.datetime.fromtimestamp(day_start(day, self._zone), dt.timezone.utc).isoformat()
                              # Google places all-day events in the calendar's own zone, up to 26 hours from this one.
                              for day in (first - dt.timedelta(days=2), after_last + dt.timedelta(days=2)))
        events, token = [], None
        for _ in range(EVENT_PAGES):
            data = await self._call(self._calendar, agent_name, 'calendar:read', 'events', guard, time_min=time_min,
                                    time_max=time_max, limit=EVENT_PAGE, **({'page_token': token} if token else {}))
            if not isinstance(data, dict) or not isinstance(data.get('events'), list):
                raise ToolFailed()
            events += data['events']
            token = data.get('next_page_token')
            if not token:
                break
        else:
            raise ToolFailed()  # too many to be sure that none was left out
        # Anything unreadable fails the whole answer: leaving an event out would show a busy day as free.
        found = [event_line(event, first, after_last, self._zone) for event in events]
        found = sorted((item for item in found if item is not None), key=lambda item: item[0])
        # A question about meetings leaves out entries that never are one, and says that they exist.
        listed = [item for item in found if not (meetings and item[3] in NOT_MEETINGS)]
        others = len(found) - len(listed)
        also = f'\nNot counted: {others} other calendar {"entry" if others == 1 else "entries"}, such as focus time, birthdays or bookings from Gmail.'
        also = also if others else ''
        one_day = (after_last - first).days == 1
        last = after_last - dt.timedelta(days=1)
        period = day_name(first) if first == last else f'{day_name(first)} to {day_name(last)}'
        if not listed:
            return f'{"No meetings" if meetings else "Nothing"} on your main Google calendar for {period}.{also}'
        header = f'Your main Google calendar for {period}:'
        if meetings:
            declined = sum(item[4] for item in listed)
            header = (f'{len(listed)} {"meeting" if len(listed) == 1 else "meetings"}'
                      f'{f", {declined} declined," if declined else ""} on your main Google calendar for {period}:')
        text, count, shown = header, 0, None
        # Room is kept for the last lines, and for the notice that a draft is still open.
        room = REPLY_LIMIT - len(DRAFT_WAITING) - len(also) - 40
        for _, day, line, *_ in listed[:EVENT_LIMIT]:
            line = f'\n{line}' if one_day or day == shown else f'\n{day_name(day)}\n{line}'
            if len(text) + len(line) > room:
                break
            text, count, shown = text + line, count + 1, day
        more = f'\n…and {len(listed) - count} more, not shown.' if count < len(listed) else ''
        return text + more + also

    async def _call(self, tools, agent_name, resource, operation, guard, **arguments):
        if not _active(guard):
            raise _Inactive()
        result = await tools.execute(agent_name, resource, operation, identity_guard=guard, **arguments)
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise ToolFailed()
        return result.get('data')
