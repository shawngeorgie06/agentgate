"""What the first text of a day adds to the jobs: what agents did in the night, and what waits for the owner.

Only counts and fixed words come from here. What an agent chose to write stays out.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter

from broker.services import base_and_account

DONE = {'gmail:send': ('email sent', 'emails sent'),
        'github:write': ('GitHub issue or comment posted', 'GitHub issues or comments posted'),
        'calendar:write': ('calendar change', 'calendar changes')}


def at(day: dt.date, hour: int, zone=None) -> dt.datetime:
    """That hour on a clock in ``zone``, or on this computer's."""
    moment = dt.datetime.combine(day, dt.time(hour))
    return moment.replace(tzinfo=zone) if zone is not None else moment.astimezone()


def count(number: int, one: str, more: str | None = None) -> str:
    return f'{number} {one if number == 1 else more or one + "s"}'


class Night:
    """What is known outside the list of jobs. ``waiting``: requests of agents that the owner can still answer."""

    def __init__(self, waiting: int, audit):
        self.waiting, self._audit = waiting, audit

    def lines(self, since: dt.datetime) -> list[str]:
        lines = [f'Waiting for your approval: {count(self.waiting, "request")}.'] if self.waiting else []
        if self._audit is None:
            return lines
        try:
            rows = self._audit.since(since)
        except OSError:
            return [*lines, 'The activity of the night could not be read.']
        done, late, unclear = Counter(), 0, 0
        for row in rows:
            if row.get('agent') == 'operator':
                continue
            kind = base_and_account(str(row.get('credential_requested')))[0]
            done[kind] += row.get('decision') == 'completed'
            late += row.get('decision') == 'expired'
            unclear += row.get('decision') == 'uncertain' and kind in DONE
        made = [count(done[kind], *words) for kind, words in DONE.items() if done[kind]]
        if late:
            lines.append(f'Ran out without your answer: {count(late, "request")}.')
        if unclear:
            lines.append(f'Not certain whether it worked: {count(unclear, "request")}. Look in Activity before trying again.')
        if made:
            lines.append(f'Done by your agents: {", ".join(made)}.')
        return lines
