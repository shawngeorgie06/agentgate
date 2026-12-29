"""Tell the owner through macOS that a request is waiting, even when the operator app is closed.

A notification says who asks and for which access, never the content. It cannot answer a request, and a failure
to show one never changes a request: it still waits, expires and is denied as before.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import tempfile
import time
import unicodedata
from pathlib import Path

from broker.helper_env import minimal_helper_env
from broker.imessage_approval_text import invisible
from broker.imessage_bridge import MessagesBridgeError, verify_helper

SETTINGS_FILE = 'notifications.json'
CHECK_SECONDS = 1
# A burst of requests makes one sound, not twenty.
ALERT_GAP_SECONDS = 10
HELPER_TIMEOUT_SECONDS = 15
# How long the app page waits for the owner to answer macOS. The question itself is never cut short:
# macOS takes that as a refusal and does not ask again.
AUTHORIZE_WAIT_SECONDS = 20
NAME_LIMIT = 64
BLOCKED_EXIT = 3
BLOCKED = 'macOS is blocking notifications from AgentGate. Allow them in System Settings → Notifications → AgentGate.'
FAILED = 'AgentGate could not show a Mac notification. Keep the app open, or rebuild the notification app.'
UNANSWERED = 'macOS is asking whether AgentGate may send notifications. Choose Allow, and they turn on by themselves.'


class NotifierError(Exception):
    """A fixed message for the owner."""


def default_helper(environ) -> Path:
    path = environ.get('AGENTGATE_NOTIFIER') or '~/Applications/AgentGate Notifier.app/Contents/MacOS/AgentGateNotifier'
    return Path(path).expanduser().absolute()


def _plain(text: str) -> str:
    """Agent-written text as one short visible line."""
    kept = (' ' if unicodedata.category(c) == 'Cc' else c for c in text[:NAME_LIMIT * 4] if not invisible(c))
    line = ' '.join(''.join(kept).split())
    return line if len(line) <= NAME_LIMIT else line[:NAME_LIMIT - 1] + '…'


def describe(waiting) -> str:
    """The notification for these requests, or '' when none waits."""
    if not waiting:
        return ''
    newest = waiting[-1]
    asks = f'{_plain(newest.agent)} wants {_plain(newest.credential)}.'
    if len(waiting) > 1:
        return f'{len(waiting)} requests are waiting. Newest: {asks}'
    if newest.expires_at is None:
        return asks
    until = dt.datetime.fromisoformat(newest.expires_at).astimezone()
    return f'{asks} Answer by {until.hour % 12 or 12}:{until:%M} {"AM" if until.hour < 12 else "PM"}.'


class MacNotifier:
    def __init__(self, approvals, helper, config_dir, *, check_seconds=CHECK_SECONDS, alert_gap=ALERT_GAP_SECONDS):
        self._approvals = approvals
        self._helper = Path(helper)
        self._settings_path = Path(config_dir) / SETTINGS_FILE
        self._check_seconds = check_seconds
        self._alert_gap = alert_gap
        self._enabled = self._read_enabled()
        self._problem = None
        self._task = None
        self._asking = None
        self._lock = asyncio.Lock()
        self._stopped = False

    def status(self):
        """None when the notification app is not installed."""
        if not self._installed():
            return None
        return {'enabled': self._enabled, 'problem': self._problem}

    async def start(self):
        async with self._lock:
            if self._enabled and self._installed():
                self._start_watching()

    async def stop(self):
        # Without the lock: shutdown must not wait for the owner to answer macOS.
        self._stopped = True
        if self._asking is not None:
            self._asking.cancel()
            await asyncio.gather(self._asking, return_exceptions=True)
        await self._stop_watching()

    async def enable(self):
        if self._asking is None or self._asking.done():
            self._asking = asyncio.create_task(self._ask_macos())
        await asyncio.wait({self._asking}, timeout=AUTHORIZE_WAIT_SECONDS)
        if not self._asking.done():
            self._problem = UNANSWERED
        if not self._enabled:
            raise NotifierError(self._problem or FAILED)
        return self.status()

    async def _ask_macos(self):
        code = await self._run('authorize', timeout=None)
        async with self._lock:
            if code != 0:
                self._problem = BLOCKED if code == BLOCKED_EXIT else FAILED
                return
            self._problem = None
            try:
                self._save_enabled(True)
            except OSError:
                self._problem = FAILED
                return
            self._start_watching()

    async def disable(self):
        async with self._lock:
            self._save_enabled(False)
            self._problem = None
            await self._stop_watching()
        return self.status()

    # --- watching ----------------------------------------------------------------

    def _start_watching(self):
        if not self._stopped and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._watch())

    async def _stop_watching(self):
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self._run('clear', timeout=3)

    async def _watch(self):
        # None: something from an earlier run may still be on screen, so the first pass always updates it.
        shown, seen, alerted = None, set(), -self._alert_gap
        while True:
            # The owner started these in the app, so they are already looking at it.
            waiting = [request for request in self._approvals.waiting() if request.agent != 'operator']
            ids = {request.request_id for request in waiting}
            new, text = ids - seen, describe(waiting)
            if new and time.monotonic() - alerted < self._alert_gap:
                pass  # told soon, together with any others that arrive meanwhile
            elif new or text != shown:
                if new:
                    alerted = time.monotonic()
                # Marked as handled even if showing it fails: a broken helper must not be run again every second.
                shown, seen = text, ids
                await self._show(text, quiet=not new)
            await asyncio.sleep(self._check_seconds)

    async def _show(self, text, *, quiet):
        if text:
            message = json.dumps({'title': 'Approval needed', 'body': text, 'quiet': quiet}).encode()
            code = await self._run('post', message)
        else:
            code = await self._run('clear')
        if code == 0:
            # Clearing works even while macOS blocks notifications, so it says nothing about them.
            self._problem = None if text else self._problem
        else:
            self._problem = BLOCKED if code == BLOCKED_EXIT else FAILED

    # --- helper ------------------------------------------------------------------

    def _installed(self):
        try:
            verify_helper(self._helper)
        except MessagesBridgeError:
            return False
        return True

    async def _run(self, command, message=b'', *, timeout=HELPER_TIMEOUT_SECONDS):
        """The helper's exit code, None when it took too long, or -1 when it could not run."""
        if not self._installed():
            return -1
        try:
            process = await asyncio.create_subprocess_exec(
                str(self._helper), command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, env=minimal_helper_env())
        except OSError:
            return -1
        try:
            await asyncio.wait_for(process.communicate(message), timeout)
            return process.returncode
        except asyncio.TimeoutError:
            return None
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()

    # --- setting -----------------------------------------------------------------

    def _read_enabled(self):
        try:
            return json.loads(self._settings_path.read_text(encoding='utf-8')) == {'enabled': True}
        except (OSError, ValueError):
            return False

    def _save_enabled(self, enabled):
        fd, temporary = tempfile.mkstemp(dir=self._settings_path.parent, prefix='.notifications-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump({'enabled': enabled}, handle)
            os.replace(temporary, self._settings_path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        self._enabled = enabled
