"""Operator input uses the controlling terminal, never MCP stdin/stdout."""
from __future__ import annotations

import asyncio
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


def _show(terminal: Terminal, pending, count: int):
    if count > 1:
        terminal.write(f'\n[AgentGate] {count} requests waiting; k shows the next one')
    if pending.details:
        terminal.write(f'\n{pending.details}\n')
    choices = f'[approve: y {pending.approval_code}; deny: n]' if pending.details else '[y/n]'
    terminal.write(
        f'\n[AgentGate] {json.dumps(pending.agent)} requesting '
        f'{json.dumps(pending.credential)} {choices}: '
    )
    terminal.flush()
    return pending


async def console_loop(broker: Broker, terminal: Terminal) -> None:
    terminal.write('[AgentGate] s: toggle approval mode | k: next waiting request | q: quit\n')
    prompted, told = None, -1  # the newest request that the operator has heard of
    while True:
        waiting = broker.approvals.waiting()
        # Stay on the prompted request until it is answered, expires, or is skipped.
        pending = prompted if prompted in waiting else next(iter(waiting), None)
        if pending is not prompted:
            prompted = pending
            if pending is not None:
                _show(terminal, pending, len(waiting))
            told = max((request.number for request in waiting), default=told)
        # One that can wait may stay on screen for hours. Only say so: a switch could turn a typed y into a yes to another.
        urgent = [request for request in waiting if request.hold is None and request.number > told]
        if urgent and pending.hold is not None:
            told = urgent[-1].number
            terminal.write('\n[AgentGate] another agent request is waiting now and may run out first; k shows it\n')
            terminal.flush()
        readable, _, _ = select.select([terminal], [], [], 0)
        if readable:
            line = terminal.readline()
            if not line:
                return
            command = line.strip().lower()
            if command in ('q', 'quit', 'exit'):
                return
            if command == 's':
                mode = broker.toggle_mode()
                terminal.write(f'[AgentGate] switched to {mode.upper()} mode\n')
            elif command == 'k' and len(waiting) > 1:
                # From one that can wait, first to those that cannot; they are listed first.
                first = pending.hold is not None and waiting[0].hold is None and waiting[0].number > pending.number
                prompted = _show(terminal, waiting[0 if first else (waiting.index(pending) + 1) % len(waiting)], len(waiting))
            elif pending is not None and command == 'n':
                broker.approvals.resolve(pending, False)
            elif pending is not None and command == (
                f'y {pending.approval_code}' if pending.details else 'y'
            ):
                if not broker.approvals.resolve(pending, True):
                    terminal.write('[AgentGate] too late: this request has expired\n')
            else:
                terminal.write('[AgentGate] use the displayed approval command, n to deny, k for the next request, s for mode, q to quit\n')
        await asyncio.sleep(0.05)
