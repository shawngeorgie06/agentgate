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
from broker.jobs import daytime
from broker.services import base_and_account

SETTINGS_FILE = 'notifications.json'
CHECK_SECONDS = 1
# A burst of requests makes one sound, not twenty.
ALERT_GAP_SECONDS = 10
RETRY_SECONDS = 30
HELPER_TIMEOUT_SECONDS = 15
# How long the app page waits for the owner to answer macOS. The question itself is never cut short:
# macOS takes that as a refusal and does not ask again.
AUTHORIZE_WAIT_SECONDS = 2
DISABLE_WAIT_SECONDS = 3
NAME_LIMIT = 64
BLOCKED_EXIT = 3
BLOCKED = ('macOS is blocking notifications from AgentGate. Allow them in System Settings → Notifications → AgentGate, '
           'then try again here.')
FAILED = 'AgentGate could not show a Mac notification. Keep the app open, or rebuild the notification app.'
LEFT_BEHIND = 'Mac notifications are off, but an old one may still be on screen. AgentGate keeps trying to remove it.'
# A click on the banner itself opens System Settings, and macOS counts it as a refusal.
UNANSWERED = ('macOS is asking at the top right of your screen. Point at its message and choose Options, then Allow. '
              'Do not click the message itself. If it is gone, click the date and time to find it.')


_WANTS = {
    'gmail:read': 'wants to read Gmail.', 'gmail:draft': 'wants to write a Gmail draft.',
    'gmail:send': 'wants to send an email.', 'github:read': 'wants to read GitHub.',
    'github:write': 'wants to post on GitHub.', 'calendar:read': 'wants to read Google Calendar.',
    'calendar:write': 'wants to change your calendar.',
}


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


def _until(request, zone=None) -> str:
    until = dt.datetime.fromisoformat(request.expires_at).astimezone(zone)
    return f'{until.hour % 12 or 12}:{until:%M} {"AM" if until.hour < 12 else "PM"}'


def describe(waiting) -> str:
    """The notification for these requests, or '' when none waits.

    An agent writes the name of a stored key it asks for, so that name could be a false message.
    Only AgentGate's own words appear here; the page shows the name.
    """
    if not waiting:
        return ''
    newest = max(waiting, key=lambda request: request.number)  # held ones are listed last
    resource, account = base_and_account(newest.credential)
    wants = _WANTS.get(resource) if newest.connected else None
    if wants and account:  # the owner chose this name
        wants = f'{wants[:-1]} ({account}).'
    wants = wants or 'asks for access. Open AgentGate to see to what.'
    text = f'{_plain(newest.agent)} {wants}'
    expiring = [request for request in waiting if request.expires_at is not None and request.hold is None]
    first = min(expiring, key=lambda request: request.expires_at, default=None)
    if len(waiting) > 1:
        return f'{len(waiting)} requests are waiting. Newest: {text}' + (f' The first expires at {_until(first)}.' if first else '')
    return text + (f' Answer by {_until(first)}.' if first else '')


class MacNotifier:
    def __init__(self, approvals, helper, config_dir, *, check_seconds=CHECK_SECONDS, alert_gap=ALERT_GAP_SECONDS,
                 retry_seconds=RETRY_SECONDS):
        self._approvals = approvals
        self._helper = Path(helper)
        self._settings_path = Path(config_dir) / SETTINGS_FILE
        self._check_seconds = check_seconds
        self._alert_gap = alert_gap
        self._retry = retry_seconds
        self._retry_at = 0.0
        self._enabled = self._read_enabled()
        self._problem = None
        self._task = None
        self._asking = None
        self._wanted = False
        self._lock = asyncio.Lock()
        self._stopped = False

    def status(self):
        """None when the notification app is not installed."""
        if not self._installed():
            return None
        asking = self._wanted and not self._enabled and self._asking is not None and not self._asking.done()
        return {'enabled': self._enabled, 'asking': asking, 'problem': UNANSWERED if asking else self._problem}

    async def start(self):
        async with self._lock:
            # Turned off earlier: the watcher removes what an earlier run may have left on screen, and ends.
            # It keeps trying when the notification app is missing, as that can be installed again at any time.
            if self._settings_path.exists():
                self._start_watching()

    async def stop(self):
        # Without the lock: shutdown must not wait for the owner to answer macOS.
        self._stopped = True
        if self._asking is not None:
            self._asking.cancel()
            await asyncio.gather(self._asking, return_exceptions=True)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self._run('clear', timeout=3)

    async def enable(self):
        """Turn notifications on, now or as soon as the owner allows them in macOS."""
        self._wanted = True
        if self._asking is None or self._asking.done():
            self._asking = asyncio.create_task(self._ask_macos())
        await asyncio.wait({self._asking}, timeout=AUTHORIZE_WAIT_SECONDS)
        if self._asking.done() and not self._enabled and self._wanted:
            raise NotifierError(self._problem or FAILED)
        return self.status()

    async def _ask_macos(self):
        code = await self._run('authorize', timeout=None)
        async with self._lock:
            if not self._wanted:  # turned off again before macOS was answered
                return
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
        self._wanted = False
        async with self._lock:
            self._save_enabled(False)
            self._problem = None
            if self._task is not None:
                # The watcher removes what is on screen before it ends, and keeps trying if that fails.
                self._retry_at = 0.0
                await asyncio.wait({self._task}, timeout=DISABLE_WAIT_SECONDS)
                if not self._task.done():
                    self._problem = LEFT_BEHIND
        return self.status()

    # --- watching ----------------------------------------------------------------

    def _start_watching(self):
        if not self._stopped and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._watch())

    async def _watch(self):
        # None: what is on screen is unknown, from an earlier run or a failed update, so it must be replaced.
        shown, told, alerted = None, set(), -self._alert_gap
        while self._enabled or shown != '':
            # The owner started these in the app, so they are already looking at it.
            # One that can wait for the morning is not worth waking anybody for.
            night = not daytime(dt.datetime.now(dt.timezone.utc))
            waiting = [request for request in self._approvals.waiting()
                       if request.agent != 'operator' and not (night and request.hold is not None)] if self._enabled else []
            ids, text, now = {request.request_id for request in waiting}, describe(waiting), time.monotonic()
            told &= ids
            # Within the gap a new request updates the text quietly; its alert follows with any others.
            alert = bool(ids - told) and now - alerted >= self._alert_gap
            if (alert or text != shown) and now >= self._retry_at:
                if await self._show(text, quiet=not alert):
                    shown = text
                    if alert:
                        told, alerted = ids, time.monotonic()  # a slow helper must not use up the gap
                else:
                    # Not every second: a broken helper or a blocked app may stay that way for days.
                    shown, self._retry_at = None, time.monotonic() + self._retry
                if not self._enabled:
                    continue
            await asyncio.sleep(self._check_seconds)

    async def _show(self, text, *, quiet):
        if text:
            message = json.dumps({'title': 'Approval needed', 'body': text, 'quiet': quiet}).encode()
            code = await self._run('post', message)
        else:
            code = await self._run('clear')
        if code != 0:
            self._problem = LEFT_BEHIND if not self._enabled else BLOCKED if code == BLOCKED_EXIT else FAILED
        elif text or self._problem != BLOCKED:
            # Clearing works even while macOS blocks notifications, so it says nothing about them.
            self._problem = None
        return code == 0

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
                stderr=asyncio.subprocess.DEVNULL, env=minimal_helper_env(),
                # In its own session, so that stopping the service leaves macOS's question on screen.
                start_new_session=command == 'authorize')
        except OSError:
            return -1
        try:
            async with asyncio.timeout(timeout):
                await process.communicate(message)
            return process.returncode
        except asyncio.TimeoutError:
            return None
        finally:
            if process.returncode is None and command != 'authorize':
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
