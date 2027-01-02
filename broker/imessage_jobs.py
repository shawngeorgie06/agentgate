"""Starting a job by text: a request that names one of the owner's projects is repeated back, and begins only after "go"."""
from __future__ import annotations

import datetime as dt
import re
from bisect import insort
from collections import Counter
from typing import NamedTuple

from broker.builder import WORK_MINUTES
from broker.imessage_commands import words_of
from broker.imessage_understand import DRAFT_COMMAND, calendar_plan, plain_plan
from broker.imessage_wording import one_line
from broker.jobs import JobError

GO = re.compile(r'\s*(?:go|go ahead|go for it|yes|yep|yeah|start|start it|do it)[\s.!]*', re.IGNORECASE)
CANCEL = re.compile(r'\s*(?:cancel|no|nope|stop|never\s?mind|nvm)[\s.!]*', re.IGNORECASE)
STOP_ALL = re.compile(r'\s*(?:stop|cancel|end)\s+(?:(?:the|my|all|all\s+my|this|that)\s+)?(?:jobs?|work)[\s.!]*', re.IGNORECASE)
# A question or a lookup about a project is not work on it.
_LEAD = r'\s*(?:(?:hey|hi|ok|okay|so|and|please|pls|can\s+(?:you|u)|could\s+you|would\s+you|will\s+you|i\s+wonder|do\s+you\s+know)[\s,]+)*'
_ASKS = re.compile(_LEAD + r'(?:what|how|why|who|whose|when|where|which|is|are|am|was|were|do|does|did|has|have|had|any|'
                   r'show|list|read|open|get|find|search|look\s+(?:up|for|at)|summari[sz]e|tell|explain|describe|compare|remind|know|think|give\s+me|e-?mails?)\b', re.IGNORECASE)
# 'Can you fix it?' asks for work. Any other question mark at the end does not.
_WORK_ASKED = re.compile(r'\s*(?:(?:hey|hi|ok|okay|please|pls)[\s,]+)*(?:can|could|would|will)\s+(?:you|u)\b', re.IGNORECASE)
# Without "/agent", a text is work on a project only when it says what to do. Anything else can be a note to self.
_WORK = re.compile(_LEAD + r'(?:add|fix|change|update|make|build|create|implement|remove|delete|rename|move|improve|clean\s+up|refactor|rewrite|write|'
                   r'replace|upgrade|bump|test|translate|document|speed\s+up|simplify|convert|redesign|restyle|polish|prepare|set\s+up|investigate|'
                   r'work\s+on|turn)\b', re.IGNORECASE)
_FIRST = re.compile(_LEAD + r'(?:(?:in|on|for)\s+)?(?:(?:the|my)\s+)?(?P<project>[^,:\n]{1,140}?)(?:\s+(?:app|project|repo))?\s*[,:]\s*(?P<work>.+)',
                    re.IGNORECASE | re.DOTALL)  # 'In Room Finder, fix …' and 'NotchPill: make …'
ASKED_FOR = dt.timedelta(minutes=15)
TEXTS_KEPT = 1000
TASK_LIMIT = 1000  # shown in full before the go
PLAIN_JOB_LIMIT = 2 * TASK_LIMIT  # up to here the owner hears that a job is too long; what is longer still is a note

BETWEEN = 'Something else came in between, so nothing was started. Please text the job again.'
NOT_SEEN = 'AgentGate has not seen its own question in this chat, so nothing was started. Please text the job again.'
OLD_STOP = 'That stop was sent before the job that is going now, so it goes on. To stop it, text “stop the job” again.'
LATE_JOB = 'A job you sent earlier only arrived now, after a newer one, so it was not started. To have it done, text it again.'
CANCELLED = 'Okay, nothing was started.'
NOT_SAVED = 'The job could not be saved, so nothing was started. Please text it again in a moment.'
TOO_LONG = f'That job is too long for a text. Please describe it in at most {TASK_LIMIT} characters.'


def _plain(text) -> str:
    return ' '.join(words_of(text).split()) if isinstance(text, str) else ''


# The one way to tell, for what the owner sends, for what is kept of the chat and for what AgentGate itself may send.
def is_go(text: str) -> bool:
    return GO.fullmatch(_plain(text)) is not None


def is_cancel(text: str) -> bool:
    return CANCEL.fullmatch(_plain(text)) is not None


def is_stop(text: str) -> bool:
    return STOP_ALL.fullmatch(_plain(text)) is not None


def _tidy(text: str) -> str:
    """The same lines without needless spaces, which the patterns would try in every possible way."""
    return '\n'.join(filter(None, (' '.join(line.split()) for line in text.splitlines())))


def _not_work(text: str) -> bool:
    """A question, a lookup or a draft, which are for the assistant."""
    text = _tidy(text)
    return bool(text.rstrip().endswith('?') and not _WORK_ASKED.match(text) or DRAFT_COMMAND.match(text.strip()) or _ASKS.match(text)
                or plain_plan(text) or calendar_plan(text))


# Messages can change these on the way. Any other difference is a difference: a job for "C++" is not one for "C".
_SIGNS = str.maketrans({**dict.fromkeys('“”„‟', '"'), **dict.fromkeys('‘’‚‛', "'"), '‐': '-', '‑': '-', '–': '-', '—': '--', '…': '...'})


def _as_kept(text) -> str:
    return _plain(text).translate(_SIGNS)


def _letters(text: str) -> str:
    return ''.join(filter(str.isalnum, text.casefold()))


class _Asked(NamedTuple):
    repo: str
    task: str
    when: dt.datetime
    question: str  # as it is kept of the chat
    requested: dt.datetime  # when the job was texted


class TextedJobs:
    """Texts can reach this computer late and out of order, so what counts is when each was sent."""

    def __init__(self, builder, clock):
        self._builder, self._clock = builder, clock
        self._asked = None  # the job that AgentGate's last answer asked about
        self._questions = Counter()
        self._texts = []  # (when it was sent, text, its id) of the owner's side of the chat, AgentGate's own too, oldest first

    def forget(self) -> None:
        self._asked = None
        self._texts.clear()
        self._questions.clear()

    def seen(self, text, sent: dt.datetime, message_id: str) -> None:
        """Every text from the owner's side of the chat passes here as soon as it arrives."""
        item = sent, _as_kept(text), message_id
        if item not in self._texts:
            insort(self._texts, item)
            del self._texts[:-TEXTS_KEPT]  # old ones that arrive late never push out a newer one

    def asking(self, sent: dt.datetime | None = None) -> bool:
        """Whether a question is open now, or was when this text was sent: an answer in time may have to wait for its turn."""
        if self._asked is None:
            return False
        arrived = self._arrived(self._asked.question)  # sending it can take a while
        return (sent or self._clock()) < (arrived or self._asked.when) + ASKED_FOR

    def _arrived(self, question: str) -> dt.datetime | None:
        return min((when for when, text, _ in self._texts if text == question), default=None)

    def stops(self, request: str) -> bool:
        """A stop for work that is going waits for nothing: not for its turn, and not for the hourly limit."""
        return is_stop(request) and self._builder.going()

    def may_answer(self, text: str, sent: dt.datetime, *, drafting: bool) -> bool:
        """Whether a go or a cancel without "/agent" can be meant for the open question. A go from before it was there cannot.
        With an email draft open, only the text right after the question can. Any other may be for the draft."""
        if drafting and self.asking(sent) and not self._follows(self._asked.question, sent):
            return False
        return self.asking(sent) and sent > self._asked.requested and (is_cancel(text) or is_go(text) and sent > (self._arrived(self._asked.question) or self._asked.when))

    def awaits_question(self, text: str) -> bool:
        """Whether this is a go while AgentGate's question is still on its way into the chat."""
        return is_go(text) and self.asking() and self._arrived(self._asked.question) is None

    def _named_first(self, text: str) -> str | None:
        """What a short text says after the project it begins with, if that is work: 'Open Search: fix …' is no search."""
        if len(text) > PLAIN_JOB_LIMIT:
            return None
        first = _FIRST.fullmatch(_tidy(text))
        if first is None or _WORK.match(first['work']) is None or _not_work(first['work']):
            return None
        named = _letters(first['project'])
        return first['work'] if any(named in (_letters(repo), _letters(repo.partition('/')[2])) for repo in self._builder.named_in(first['project'])) else None

    def _for_others(self, text: str) -> bool:
        return _not_work(text) and self._named_first(text) is None

    def plainly_asked(self, text: str) -> bool:
        """Whether a text without "/agent" is clearly a job for a project."""
        if len(text) > PLAIN_JOB_LIMIT or self._for_others(text):
            return False
        work = self._named_first(text) is not None or _WORK.match(_tidy(text)) is not None
        return work and bool(self._builder.named_in(text))

    def about_something_older(self, words: str, sent: dt.datetime) -> bool:
        """A go from before the open question, or a cancel from before its job, says nothing about it, and it stays open."""
        if not self.asking(sent):
            return False
        if not (is_cancel(words) or is_go(words)):
            return False
        return sent <= self._asked.requested or is_go(words) and any(text == self._asked.question and sent <= when for when, text, _ in self._texts)

    def _cancelled_since(self, sent: dt.datetime) -> bool:
        """The owner can think better of it while a job or a go waits for its turn. A cancel that may have been for a draft counts too: better nothing than unwanted work."""
        return any(when > sent and (is_cancel(text) or is_stop(text)) for when, text, _ in self._texts)

    def _follows(self, question: str, sent: dt.datetime) -> bool:
        """Whether nothing but the question and this answer was sent since the question first came, not even a copy of it."""
        asked = self._arrived(question)
        return asked is not None and asked < sent and len([when for when, _, _ in self._texts if asked <= when <= sent]) == 2

    async def reply(self, request: str, sent: dt.datetime, *, drafting: bool, texts_on: bool) -> str | None:
        """The answer to a text about a job, or None when it is about something else.

        A yes counts only right after the question itself. So the question arrived, the yes was sent after it, and nothing
        else that the yes could be meant for was sent in between, as far as it is known here by now. Other texts leave the
        question open, because a yes from before them can still be on its way.
        """
        if self.about_something_older(request, sent):
            return None
        asked = self._asked if self.asking(sent) else None
        older = asked is not None and sent <= asked.requested  # it reached this computer late and says nothing about that job
        if asked is not None and not older and (is_go(request) or is_cancel(request) or is_stop(request)):
            follows = self._follows(asked.question, sent)
            if drafting and not follows and not is_stop(request):
                return None  # the draft came after the question, so these words are for the draft
            self._asked = None
            if is_cancel(request):
                return CANCELLED
            if is_go(request):
                if self._cancelled_since(asked.requested):
                    return CANCELLED
                if self._arrived(asked.question) is None:
                    return NOT_SEEN
                return await self._start(asked.repo, asked.task, sent, texts_on) if follows else BETWEEN
        # With an email draft open, these words can be meant for it. A job that is going must be easy to stop, so that comes first.
        if is_stop(request) and not (drafting and not self._builder.going()):
            count = await self._builder.stop(sent=sent)
            if not count and self._builder.going():
                return OLD_STOP
            return ('No job was going.' if not count else 'Stopped.' if count == 1 else f'Stopped {count} jobs.')
        if drafting or self._for_others(request):
            return None
        repos = self._builder.named_in(request)
        if not repos:
            return None
        if len(repos) > 1:
            return 'That names more than one of your projects. Text one job for each.'
        task = one_line(request, len(request) + 1)  # what is shown is exactly what Claude Code gets
        if len(task) > TASK_LIMIT:
            return TOO_LONG
        if self._cancelled_since(sent):
            return CANCELLED
        if older and self.asking():
            return LATE_JOB
        return self._ask(repos[0], task, sent)

    def _ask(self, repo, task, sent):
        question = (f'New job for {repo}: “{task}”\n\nClaude Code works on a copy for up to {WORK_MINUTES} minutes. '
                'You get one pull request to look at. It cannot merge or publish.\n\nReply “go” to start, or “cancel”.')
        # Each question is a text of its own, or one that did not arrive could be taken for an equal one from before.
        kept = _as_kept(question)
        self._questions[kept] += 1
        if self._questions[kept] > 1:
            question += f' (Asked {self._questions[kept]} times.)'
        self._asked = _Asked(repo, task, self._clock(), _as_kept(question), sent)
        return question

    async def _start(self, repo, task, sent, texts_on):
        try:
            before = await self._builder.start(repo, task, sent)
        except JobError as error:
            return f'{error} Nothing was started.'
        except Exception:  # a busy or damaged file must not end the connection, which approvals use as well
            return NOT_SAVED
        begun = 'Started.' if not before else f'Saved. {before} {"job goes" if before == 1 else "jobs go"} first.'
        then = 'I’ll text you when it’s done.' if texts_on else 'See AgentGate → Jobs for how it goes.'
        return f'{begun} {then} To stop it, text “stop the job”.'
