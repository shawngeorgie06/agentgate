"""Operator input uses the controlling terminal, never MCP stdin/stdout."""
from __future__ import annotations

import asyncio
import collections
import select
import os
import json

from broker.mcp_server import Broker


class Terminal:
    def __init__(self, fd: int) -> None:
        self.reader = os.fdopen(fd, 'rb', buffering=0)
        self.writer = os.fdopen(os.dup(fd), 'w', encoding='utf-8', buffering=1)

    def fileno(self):
        return self.reader.fileno()

    def readline(self):
        return self.reader.readline().decode('utf-8', errors='replace')

    def write(self, text):
        self.writer.write(text)
        self.writer.flush()

    def flush(self):
        self.writer.flush()

    def close(self):
        self.reader.close()
        self.writer.close()


def open_terminal() -> Terminal | None:
    try:
        return Terminal(os.open('/dev/tty', os.O_RDWR))
    except OSError:
        return None


TOO_LATE = '[AgentGate] too late: that request is no longer waiting, so this answer does not count\n'


def _show(terminal: Terminal, pending, count: int, coded: bool):
    if count > 1:
        terminal.write(f'\n[AgentGate] {count} requests waiting; k shows the next one')
    if pending.details:
        terminal.write(f'\n{pending.details}\n')
    choices = f'[approve: y {pending.approval_code}; deny: n]' if coded else '[y/n]'
    terminal.write(
        f'\n[AgentGate] {json.dumps(pending.agent)} requesting '
        f'{json.dumps(pending.credential)} {choices}: '
    )
    terminal.flush()
    return pending


async def console_loop(broker: Broker, terminal: Terminal) -> None:
    terminal.write('[AgentGate] s: toggle approval mode | k: next waiting request | q: quit\n')
    prompted, answered = None, False  # the request on screen, and whether it was answered here
    yes, offered = None, collections.deque(maxlen=50)  # what approves it, and what was offered for each request lately
    lapsed = False  # a request left the screen unanswered, and a line begun for it may still come
    shown, told = set(), set()  # waiting requests that were on screen, and those that were announced

    def show(request, count):
        nonlocal yes
        shown.add(request.request_id)
        coded = bool(request.details) or lapsed
        yes = f'y {request.approval_code}' if coded else 'y'
        offered.append((request.request_id, yes))
        return _show(terminal, request, count, coded)
    while True:
        waiting = broker.approvals.waiting()
        ids = {request.request_id for request in waiting}
        shown &= ids
        told &= ids
        # Stay on the prompted request until it is answered, expires, or is skipped.
        pending = prompted if prompted in waiting else next(iter(waiting), None)
        if pending is not prompted:
            if prompted is not None:
                lapsed = lapsed or not answered
            prompted, answered = pending, False
            if pending is not None:
                show(pending, len(waiting))
        # One that can wait may stay on screen for hours. Only say so: a switch could turn a typed y into a yes to another.
        unseen = [request for request in waiting if request.hold is None and request.request_id not in shown]
        if pending is not None and pending.hold is not None and any(request.request_id not in told for request in unseen):
            told.update(request.request_id for request in unseen)
            terminal.write('\n[AgentGate] another agent request is waiting and may run out first; k shows it\n')
            terminal.flush()
        readable, _, _ = select.select([terminal], [], [], 0)
        if readable:
            line = terminal.readline()
            if not line:
                return
            command, late, lapsed = line.strip().lower(), lapsed, False
            if command in ('q', 'quit', 'exit'):
                return
            if command == 's':
                mode = broker.toggle_mode()
                terminal.write(f'[AgentGate] switched to {mode.upper()} mode\n')
            elif command == 'k' and len(waiting) > 1:
                following = waiting[(waiting.index(pending) + 1) % len(waiting)]
                # From one that can wait, first to what was announced.
                prompted = show(unseen[0] if pending.hold is not None and unseen else following, len(waiting))
            elif pending is not None and command == 'n':
                answered = broker.approvals.resolve(pending, False)
            elif pending is not None and command == yes:
                answered = broker.approvals.resolve(pending, True)
                if not answered:
                    terminal.write(TOO_LATE)
            elif (command != 'y' or late) and any(command == old and gone not in ids for gone, old in offered):  # a bare y may only be short for the code on screen
                terminal.write(TOO_LATE)
            else:
                terminal.write('[AgentGate] use the displayed approval command, n to deny, k for the next request, s for mode, q to quit\n')
        await asyncio.sleep(0.05)
