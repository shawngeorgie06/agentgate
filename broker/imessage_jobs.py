"""Starting a job by text: a request that names one of the owner's projects is repeated back, and begins only after "go"."""
from __future__ import annotations

import datetime as dt
import re

from broker.builder import WORK_MINUTES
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
ASKED_FOR = dt.timedelta(minutes=15)
TASK_LIMIT = 1000  # shown in full before the go

BETWEEN = 'Something else came in between, so nothing was started. Please text the job again.'
CANCELLED = 'Okay, nothing was started.'
NOT_SAVED = 'The job could not be saved, so nothing was started. Please text it again in a moment.'
TOO_LONG = f'That job is too long for a text. Please describe it in at most {TASK_LIMIT} characters.'


class TextedJobs:
    def __init__(self, builder, clock):
        self._builder, self._clock = builder, clock
        self._asked = None  # (repo, task, when, question) of the job that AgentGate's last answer asked about
        self._last, self._sent = '', None  # the text that was sent last, of all that reached this computer, and when

    def forget(self) -> None:
        self._asked, self._last, self._sent = None, '', None

    def seen(self, text, sent: dt.datetime) -> str | None:
        """Every text from the owner's side of the chat passes here, and AgentGate's own too. Returns the one sent before it.

        Texts can reach this computer late and out of order, so the time of sending counts. A late one was not sent after
        the newest here, so it cannot be an answer to that: None is returned, and the newest stays the newest.
        """
        if self._sent is not None and sent < self._sent:
            return None
        before = self._last if sent != self._sent else None
        self._last, self._sent = ' '.join(text.split()) if isinstance(text, str) else '', sent
        return before

    def asking(self) -> bool:
        return self._asked is not None and self._clock() < self._asked[2] + ASKED_FOR

    async def reply(self, request: str, before: str | None, *, drafting: bool, texts_on: bool) -> str | None:
        """The answer to a text about a job, or None when it is about something else.

        ``before`` is the text just before this one. A yes counts only when that is the question itself. So the question
        arrived, the yes came after it, and nothing else that the yes could be meant for came in between.
        """
        asked, self._asked = self._asked if self.asking() else None, None  # a yes is only for the text just before it
        if asked is not None and GO.fullmatch(request):
            if before != asked[3]:
                return BETWEEN
            return await self._start(asked[0], asked[1], texts_on)
        if asked is not None and CANCEL.fullmatch(request):
            return CANCELLED
        if STOP_ALL.fullmatch(request):
            count = await self._builder.stop()
            return ('No job was going.' if not count else 'Stopped.' if count == 1 else f'Stopped {count} jobs.')
        if request.rstrip().endswith('?') and not _WORK_ASKED.match(request):
            return None
        if drafting or DRAFT_COMMAND.match(request.strip()) or _ASKS.match(request) or plain_plan(request) or calendar_plan(request):
            return None
        repos = self._builder.named_in(request)
        if not repos:
            return None
        if len(repos) > 1:
            return 'That names more than one of your projects. Text one job for each.'
        task = one_line(request, len(request) + 1)  # what is shown is exactly what Claude Code gets
        if len(task) > TASK_LIMIT:
            return TOO_LONG
        return self._ask(repos[0], task)

    def _ask(self, repo, task):
        question = (f'New job for {repo.partition("/")[2]}: “{task}”\n\nClaude Code works on a copy for up to {WORK_MINUTES} minutes. '
                'You get one pull request to look at. It cannot merge or publish.\n\nReply “go” to start, or “cancel”.')
        self._asked = repo, task, self._clock(), ' '.join(question.split())
        return question

    async def _start(self, repo, task, texts_on):
        try:
            before = await self._builder.start(repo, task)
        except JobError as error:
            return f'{error} Nothing was started.'
        except Exception:  # a busy or damaged file must not end the connection, which approvals use as well
            return NOT_SAVED
        begun = 'Started.' if not before else f'Saved. {before} {"job goes" if before == 1 else "jobs go"} first.'
        then = 'I’ll text you when it’s done.' if texts_on else 'See AgentGate → Jobs for how it goes.'
        return f'{begun} {then} To stop it, text “/agent stop the job”.'
