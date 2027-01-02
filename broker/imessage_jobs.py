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
_ASKS = re.compile(r'\s*(?:what|how|why|who|whose|when|where|which|is|are|am|was|were|do|does|did|has|have|had|any|'
                   r'show|list|read|open|get|find|search|look\s+(?:up|for)|summari[sz]e|tell\s+me|e-?mails?)\b', re.IGNORECASE)
ASKED_FOR = dt.timedelta(minutes=15)
TASK_LIMIT = 2000

CANCELLED = 'Okay, nothing was started.'
NOT_SAVED = 'The job could not be saved, so nothing was started. Please text it again in a moment.'
TOO_LONG = f'That job is too long for a text. Please describe it in at most {TASK_LIMIT} characters.'


class TextedJobs:
    def __init__(self, builder, clock):
        self._builder, self._clock = builder, clock
        self._asked = None  # (repo, task, when) of the job that the last text asked about

    def forget(self) -> None:
        self._asked = None

    def waiting(self, date) -> bool:
        """Whether a "go" sent at this time can be about the job that was asked about."""
        return self._asked is not None and date is not None and self._asked[2] < date and self._clock() < self._asked[2] + ASKED_FOR

    async def reply(self, request: str, date, *, drafting: bool, texts_on: bool) -> str | None:
        """The answer to a text about a job, or None when it is about something else."""
        asked, self._asked = self._asked if self.waiting(date) else None, None  # a yes is only for the text just before it
        if asked is not None and GO.fullmatch(request):
            return await self._start(asked[0], asked[1], texts_on)
        if asked is not None and CANCEL.fullmatch(request):
            return CANCELLED
        if STOP_ALL.fullmatch(request):
            count = await self._builder.stop()
            return ('No job was going.' if not count else 'Stopped.' if count == 1 else f'Stopped {count} jobs.')
        if drafting or DRAFT_COMMAND.match(request.strip()) or _ASKS.match(request) or plain_plan(request) or calendar_plan(request):
            return None
        repos = self._builder.named_in(request)
        if not repos:
            return None
        if len(repos) > 1:
            return 'That names more than one of your projects. Text one job for each.'
        if len(request) > TASK_LIMIT:
            return TOO_LONG
        return self._ask(repos[0], request)

    def _ask(self, repo, task):
        self._asked = repo, task, self._clock()
        return (f'New job for {repo.partition("/")[2]}: “{one_line(task, 300)}”\n\nClaude Code works on a copy for up to {WORK_MINUTES} minutes. '
                'You get one pull request to look at. It cannot merge or publish.\n\nReply “go” to start, or “cancel”.')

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
