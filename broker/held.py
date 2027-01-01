"""Changes an agent asks for in a job, kept for the owner while the agent goes on.

They run the ordinary tools, so the same checks and the same approval apply. Only the waiting differs: for up to a
day, and without the agent. Nothing here can approve anything, and what was waiting ends when AgentGate stops.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import sqlite3
import sys
from contextlib import contextmanager

from fastmcp.exceptions import ValidationError

from broker.approval import Hold, holding
from broker.jobs import JobError, to_the_end

# Changes that the owner must always approve, and whose result an agent does not need to go on.
CAN_WAIT = ('gmail.send_draft', 'github.create_issue', 'github.create_comment', 'calendar.create_event',
            'calendar.change_event', 'calendar.cancel_event', 'calendar.answer_invitation')
HOLD_FOR = dt.timedelta(hours=24)
MAX_HELD = 10  # of one agent
ARGUMENTS_LIMIT = 200_000
SAVE_AGAIN, SAVE_AGAIN_MOST = 5.0, 300.0  # seconds


class HeldRequests:
    def __init__(self, mcp, broker):
        self._mcp, self._broker = mcp, broker
        self._removing = []  # jobs that the owner is removing right now
        self._tasks = {}  # task -> its hold; the event loop keeps no reference of its own

    async def request(self, agent: str, job_id, tool, arguments) -> dict:
        """Run one tool whose approval may wait. Returns as soon as it waits, or with the result if it does not."""
        if tool not in CAN_WAIT:
            raise JobError('This tool cannot wait for the owner. These can: ' + ', '.join(CAN_WAIT) + '.')
        if not isinstance(arguments, dict) or 'agent' in arguments:
            raise JobError("arguments must be an object with the tool's own arguments, without agent.")
        try:
            arguments = json.loads(json.dumps(arguments))  # a copy that nobody can change
        except (TypeError, ValueError):
            raise JobError('arguments must be JSON data.') from None
        if len(json.dumps(arguments)) > ARGUMENTS_LIMIT:
            raise JobError('arguments are too long.')
        return await to_the_end(self._start(agent, job_id, tool, arguments))

    async def _start(self, agent, job_id, tool, arguments):
        if sum(hold.agent == agent for hold in self._tasks.values()) >= MAX_HELD:
            raise JobError('Too many of your requests are still waiting for the owner. Go on without this one.')
        jobs = self._broker.jobs
        hold = Hold(agent=agent, job_id=job_id, until=dt.datetime.now(dt.timezone.utc) + HOLD_FOR,
                    revision=self._broker.policy_revision, dropped=job_id in self._removing)
        work = asyncio.create_task(self._carry_out(jobs, hold, tool, arguments))
        self._tasks[work] = hold
        work.add_done_callback(self._ended)
        asked = asyncio.create_task(hold.asked.wait())
        try:
            await asyncio.wait({work, asked}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            asked.cancel()
        if work.done():
            return work.result()
        if hold.outcome is not None:
            return hold.outcome
        return {'request_id': hold.request_id, 'status': 'waiting', 'until': hold.until.isoformat(timespec='seconds')}

    def _ended(self, work):
        self._tasks.pop(work, None)
        if not work.cancelled():
            work.exception()  # seen, so that asyncio does not log its text when nobody waits for it any more

    async def _carry_out(self, jobs, hold, tool, arguments):
        hold.request_id, hold.job = await asyncio.to_thread(jobs.hold, hold.agent, hold.job_id, tool)
        holding.set(hold)  # only in this task
        try:
            result = (await (await self._mcp.get_tool(tool)).run(arguments)).structured_content
            if not isinstance(result, dict):
                raise TypeError()
        except Exception as error:  # its text may hold anything
            hold.uncertain = hold.sent
            result = {'ok': False, 'reason': (
                'The request failed. The result may be uncertain; check before asking again.' if hold.uncertain
                else f'The arguments do not fit {tool}.' if isinstance(error, ValidationError) else 'The request failed.')}
        status = ('done' if result.get('ok') is True else 'uncertain' if hold.uncertain
                  else hold.answer if hold.answer in ('refused', 'expired') else 'failed')
        outcome = {'request_id': hold.request_id, 'status': status, 'result': result}
        await self._save(jobs, hold, outcome)
        return outcome

    async def _save(self, jobs, hold, outcome):
        """Until it works: the list would otherwise say that it still waits for an answer."""
        wait = SAVE_AGAIN
        while True:
            try:
                return await asyncio.to_thread(jobs.end_request, hold.request_id, outcome['status'], outcome['result'])
            except (OSError, sqlite3.Error, ValueError):
                if wait == SAVE_AGAIN:
                    print('[AgentGate] the result of a request from a job could not be saved yet; see Activity.', file=sys.stderr)
            hold.outcome = outcome
            hold.asked.set()  # the agent does not have to wait for this
            await asyncio.sleep(wait)
            wait = min(wait * 2, SAVE_AGAIN_MOST)

    @contextmanager
    def removing(self, job_id):
        """While the owner removes this job: what it asked for is refused, and so is what it asks for meanwhile."""
        self._removing.append(job_id)
        try:
            for hold in self._tasks.values():
                if hold.job_id == job_id:
                    hold.drop()
            for request in self._broker.approvals.waiting():
                if request.hold is not None and request.hold.job_id == job_id:
                    self._broker.approvals.resolve(request, False)
            yield
        finally:
            self._removing.remove(job_id)
