"""Owner-facing iMessage agent service: self-chat pairing, enablement, and the paired command loop.

The service owns the persisted pairing settings (config_dir/imessage.json, private 0600), runs at
most one pairing session and one command loop at a time, and fails closed: anything unreadable,
stale, revoked, or unavailable disables the loop rather than replying.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import functools
import hmac
import os
import secrets
import sqlite3
import sys
from functools import partial
from pathlib import Path

from broker.apple_model import AppleModel
from broker.brief import Night
from broker.imessage_agent import MessageAgent, asks_for_draft
from broker.imessage_approval_text import announcement
from broker.imessage_bridge import MessagesBridge, MessagesBridgeError, is_self_chat, verify_helper
from broker.imessage_commands import HOURLY_APPROVALS, CommandLimiter, Conversation, RecentIds, parse_answer, parse_approval, parse_command, parse_plain, visible_text
from broker.imessage_jobs import TextedJobs, is_cancel, is_go, is_stop
from broker.imessage_settings import (
    CONNECT_CODES, ERR_ACCESS, ERR_EXPIRED, ERR_JOBS, ERR_LOOP, ERR_MODEL, ERR_NOT_PAIRED, ERR_REVOKED, ERR_SAVE,
    ERR_STALE, ERR_STYLE_RESET, ERR_UNAVAILABLE, ERR_UNREADABLE, RESTART_CODES, SETTINGS_FILE, read_settings,
    write_settings,
)
from broker.imessage_state import MessageLedger, MessageLedgerError
from broker.imessage_style import MIN_MESSAGES, TextingStyle
from broker.imessage_understand import calendar_plan, plain_plan
from broker.jobs import JobError, daytime, quoted, to_the_end

PAIRING_POLL_SECONDS = 2.0
SUMMARY_SECONDS = 15.0
APPROVAL_POLL_SECONDS = 2.0  # a new request is announced at once; this finds what could not be then
WORKING_AFTER_SECONDS = 4.0
QUESTION_SECONDS, QUESTION_TRIES = 5.0, 50  # how long a go waits for AgentGate's question to appear in the chat
APPROVAL_TRACK_LIMIT = 256
APPROVAL_ANNOUNCE_LIMIT = 5  # undecided requests announced at once
PAIRING_TTL = dt.timedelta(minutes=10)
PAIRING_HISTORY_LIMIT = 10
CHAT_LIST_LIMIT = 25
RETRY_BASE_SECONDS = 5.0
RETRY_CAP_SECONDS = 300.0
MODEL_TTL = dt.timedelta(seconds=60)
STABLE_AFTER = dt.timedelta(seconds=60)
RECENT_LIMIT = 20
PLAIN_LIMIT = 300  # a plain question is short, and must be answered as it was recognised
PLAIN_FOR = dt.timedelta(hours=1)  # an older text without "/agent" came back from history, or has been waiting too long
STYLE_FILE = 'imessage-style.json'
PAIRED_CONFIRMATION = 'AgentGate paired.'
RATE_NOTICE = 'AgentGate has answered as many texts as it may in an hour. Please try again later.'
CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
NO_MATCH_REPLY = 'No pending approval matches that code.'
APPROVED_REPLY = 'Approved.'
DENIED_REPLY = 'Denied.'
NO_ANSWER_REPLY = 'Put your answer after the code, in the same text.'
NOT_SAVED_REPLY = 'Your answer could not be saved. Please send it again in a moment.'
WORKING = {'gmail': 'Checking your email…', 'github': 'Checking GitHub…', 'calendar': 'Checking your calendar…'}

PROBLEM_AFTER = 3  # failed connections in a row before the whole app shows it


class ModelError(Exception):
    """The local model helper returned a failure envelope."""


class _Restart(Exception):
    """Restart the bridge, and with it the imsg helper, resuming after the current cursor."""


def _serialized(method):
    """Run one service mutation at a time, so concurrent requests cannot orphan a loop or pairing task."""
    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        async with self._lock:
            return await method(self, *args, **kwargs)
    return wrapper


def _to_the_end(function, *arguments):
    return to_the_end(asyncio.to_thread(function, *arguments))


def _next_failures(failures, connected_at, now):
    """Failure count after a dropped stream. Only a stream that stayed up for STABLE_AFTER starts a fresh backoff."""
    if connected_at is not None and now - connected_at >= STABLE_AFTER:
        return 1
    return failures + 1


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _data(result):
    if not isinstance(result, dict) or result.get('ok') is not True or not isinstance(result.get('data'), dict):
        code = result.get('code') if isinstance(result, dict) else None
        raise ModelError(code if isinstance(code, str) else 'model_failed')
    return result['data']


class UnavailableIMessageService:
    """Stands in for IMessageService when its state cannot be opened, so the rest of the broker still starts."""

    def __init__(self, error):
        self._error = error

    def status(self):
        return {'available': False, 'enabled': False, 'paired': False, 'running': False, 'approvals': False, 'summaries': False,
                'agent': None,
                'model': {'available': False, 'reason': 'iMessage is not available on this broker.'},
                'pairing': None, 'recent': [], 'style': {'messages': 0, 'learning': True, 'needed': MIN_MESSAGES},
                'error': self._error, 'connected': False, 'grant_path': None}

    def problem(self):
        return self._error

    async def snapshot(self):
        return self.status()

    async def start(self):
        return None

    async def stop(self):
        return None

    async def start_pairing(self, agent_id):
        return self.status()

    async def cancel_pairing(self):
        return self.status()

    async def enable(self):
        return self.status()

    async def disable(self):
        return self.status()

    async def unpair(self):
        return self.status()

    async def reset_style(self):
        return self.status()

    async def enable_approvals(self):
        return self.status()

    async def disable_approvals(self):
        return self.status()

    async def enable_summaries(self):
        return self.status()

    async def disable_summaries(self):
        return self.status()


class AsyncAppleModel:
    """Async adapter over AppleModel. Blocking helper calls run in a worker thread."""

    def __init__(self, apple):
        self._apple = apple

    async def plan(self, prompt, history=''):
        return _data(await asyncio.to_thread(self._apple.plan, prompt, history))

    async def draft_reply(self, prompt, context):
        return _data(await asyncio.to_thread(self._apple.draft_reply, prompt, context))

    async def draft_request(self, prompt):
        return _data(await asyncio.to_thread(self._apple.draft_request, prompt))

    async def answer(self, prompt, context, history='', style=''):
        data = _data(await asyncio.to_thread(self._apple.answer, prompt, context, history, style))
        text = data.get('text')
        if not isinstance(text, str):
            raise ModelError('model_failed')
        return text

    def availability(self):
        result = self._apple.availability()
        if isinstance(result, dict) and result.get('ok') is True and isinstance(result.get('data'), dict):
            data = result['data']
            return {'available': data.get('available') is True, 'reason': str(data.get('reason', ''))[:200]}
        reason = result.get('reason') if isinstance(result, dict) else None
        return {'available': False, 'reason': reason if isinstance(reason, str) else 'Local model unavailable.'}


def _helper_ready(path: Path) -> bool:
    try:
        verify_helper(path)
    except MessagesBridgeError:
        return False
    return True


class _Halt(Exception):
    """Stops the command loop and disables the agent with a safe reason code."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


class IMessageService:
    def __init__(self, config_dir, registry, gmail_tools, github_tools, *, imsg_path, model_helper_path,
                 audit=None, bridge_factory=None, model=None, clock=None, approvals=None,
                 calendar_tools=None, jobs=None, builder=None):
        self._config_dir = Path(config_dir).expanduser().absolute()
        self._settings_path = self._config_dir / SETTINGS_FILE
        self._registry = registry
        self._imsg_path = Path(imsg_path).expanduser().absolute()
        self._model_helper_path = Path(model_helper_path).expanduser().absolute()
        self._ledger = MessageLedger(registry, clock or _utcnow)
        self._bridge_factory = bridge_factory or self._default_bridge
        if model is None:
            model = AsyncAppleModel(AppleModel(self._model_helper_path))
        self._model = model
        self._agent = MessageAgent(audit, gmail_tools, github_tools, model, clock=lambda: self._clock(),
                                   calendar_tools=calendar_tools)
        self._audit = audit
        self._approvals = approvals
        self._jobs = jobs
        # Held while a summary is prepared and while its switch is changed, so that neither sees half of the other.
        self._summary_lock, self._turning_off = asyncio.Lock(), False
        self._saving = set()  # answers that are being saved; the event loop keeps no reference of its own
        self._pairings = 0  # how many were made, so that a choice meant for one is not saved for the next
        self._forget_requests()
        self._cursor = 0
        self._clock = clock or _utcnow
        self._draft_since = None  # when the text that opened the draft was sent
        self._texted = TextedJobs(builder, self._clock) if builder is not None else None
        self._limiter = CommandLimiter()
        self._answer_limiter = CommandLimiter()
        self._approval_limiter = CommandLimiter(HOURLY_APPROVALS)  # so that questions never use up an approval
        self._conversation = Conversation()
        self._style = TextingStyle(self._config_dir / STYLE_FILE)
        self._settings, self._error = read_settings(self._settings_path)
        self._unreadable = self._error == ERR_UNREADABLE
        if self._settings['halted'] and self._settings['paired'] and not self._settings['enabled']:
            self._error = self._settings['halted']
        self._loop_task = None
        self._connected = False
        self._stalled = None
        self._pairing = None
        self._pairing_task = None
        self._lock = asyncio.Lock()
        self._model_value = None
        self._model_checked_at = None

    # --- status ----------------------------------------------------------------

    async def snapshot(self):
        """Status for the operator app. Refreshes an expired model check in a worker thread, never on the loop."""
        await self._refresh_model()
        return self.status()

    def status(self):
        paired = self._paired()
        return {
            'available': self._helpers_ready(),
            'enabled': self._settings['enabled'] and not self._unreadable,
            'paired': paired is not None,
            'running': self._loop_running(),
            'approvals': self._approvals_on(),
            'summaries': self._summaries_on(),
            'agent': {'id': paired['agent_id'], 'name': paired['agent_id']} if paired else None,
            'model': self._model_availability(),
            'pairing': self._pairing_view(),
            'recent': self._recent(),
            'style': {'messages': self._style.count(), 'learning': self._style.count() < MIN_MESSAGES,
                      'needed': MIN_MESSAGES},
            'error': self._error,
            'connected': self._connected,
            # Full Disk Access belongs to this exact Python, so a Python update can drop it.
            'grant_path': os.path.realpath(sys.executable) if self._error == ERR_ACCESS else None,
        }

    def problem(self):
        """Why iMessage is on but not working, or stopped by itself. None when it works or the owner turned it off."""
        if self._unreadable:
            return ERR_UNREADABLE
        if self._settings['enabled']:
            return self._stalled
        return self._settings['halted'] if self._paired() is not None else None

    def _stall(self, code):
        """Record a lasting problem, with one private log line each time the reason changes. Codes only, no content."""
        if code == self._stalled:
            return
        self._stalled = code
        try:
            print(f'[AgentGate] iMessage {"is not working: " + code if code else "is connected again"}.', file=sys.stderr)
        except (OSError, ValueError):
            pass  # A full disk or closed output must not stop the retries.

    def _paired(self):
        return None if self._unreadable else self._settings['paired']

    def _forget_requests(self):
        """Requests announced before a pairing change are no longer approvable over iMessage."""
        self._attempted_requests = RecentIds(APPROVAL_TRACK_LIMIT)
        self._delivered_requests = RecentIds(APPROVAL_TRACK_LIMIT)

    def _audit_operator(self, resource, policy, decision):
        if self._audit is not None:
            self._audit.log(agent='operator', credential_requested=resource, policy_matched=policy,
                            decision=decision, mode='imessage', token_expiry=None)

    def _approvals_on(self):
        return self._approvals is not None and not self._unreadable and self._settings['approvals'] is True

    def _summaries_on(self):
        paired = self._paired()
        return self._jobs is not None and paired is not None and self._jobs.text_chat == paired['chat_id']

    def _may_answer(self, date):
        """Whether job texts are on, and were when this was sent. The helper can be late with a text from before."""
        return self._summaries_on() and not self._turning_off and date is not None and date > self._jobs.texts_since

    async def _choose_text_chat(self, chat_id, then=None):
        """Save it, and do ``then`` before any other choice can be saved."""
        pairing = self._pairings
        self._turning_off = chat_id is None  # stops a summary that is being prepared right now
        try:
            async with self._summary_lock:
                if chat_id is not None and self._pairings != pairing:
                    return False  # a new pairing was made while this waited, and starts with them off
                await _to_the_end(self._jobs.send_texts_to, chat_id)
                if then is not None:
                    then()
            return True
        except (sqlite3.Error, ValueError):
            return False
        finally:
            self._turning_off = False

    def _loop_running(self):
        return self._loop_task is not None and not self._loop_task.done()

    def _pairing_view(self):
        pairing = self._pairing
        if pairing is None:
            return None
        return {'code': pairing['code'], 'expires_at': pairing['expires_at'].isoformat()}

    def _recent(self):
        try:
            return self._ledger.list_recent(RECENT_LIMIT)
        except MessageLedgerError:
            return []

    def _model_availability(self):
        """The last checked model state. Never runs the helper, so it is safe to call from the event loop."""
        if self._model_value is None:
            return {'available': False, 'reason': 'The local model has not been checked yet.'}
        return self._model_value

    async def _refresh_model(self):
        """Check the local model in a worker thread, at most once per MODEL_TTL."""
        now = self._clock()
        if self._model_checked_at is not None and now - self._model_checked_at < MODEL_TTL:
            return
        try:
            result = await asyncio.to_thread(self._model.availability)
            self._model_value = {'available': result.get('available') is True,
                                 'reason': str(result.get('reason', ''))[:200]}
        except Exception:
            self._model_value = {'available': False, 'reason': 'The local model could not be checked.'}
        self._model_checked_at = now

    def _model_ready(self):
        return self._model_availability()['available']

    def _helpers_ready(self):
        return _helper_ready(self._imsg_path) and _helper_ready(self._model_helper_path)

    def _agent_active(self, agent_id) -> bool:
        try:
            return any(a.get('id') == agent_id and a.get('status') == 'active'
                       for a in self._registry.list_agents())
        except Exception:
            return False

    def _can_run(self) -> bool:
        return (not self._unreadable and self._settings['enabled'] and self._paired() is not None
                and self._model_ready() and self._helpers_ready())

    def _default_bridge(self, chat_id):
        if chat_id is None:
            return MessagesBridge.for_pairing(self._imsg_path)
        return MessagesBridge(self._imsg_path, paired_chat_id=chat_id)

    def _database_identity(self):
        return self._bridge_factory(None).database_identity()

    def _settings_with(self, **changes):
        settings = {'enabled': self._settings['enabled'], 'paired': self._settings['paired'],
                    'halted': self._settings['halted'], 'approvals': self._settings['approvals']}
        settings.update(changes)
        return settings

    def _save(self, settings) -> bool:
        try:
            write_settings(self._config_dir, self._settings_path, settings)
        except OSError:
            self._error = ERR_SAVE
            return False
        self._settings = settings
        self._unreadable = False
        return True

    # --- pairing ---------------------------------------------------------------

    @_serialized
    async def start_pairing(self, agent_id):
        if not isinstance(agent_id, str) or not self._agent_active(agent_id):
            raise ValueError('Choose an active agent to pair.')
        await self._stop_loop()
        await self._cancel_pairing()
        if not self._unreadable and self._settings['enabled']:
            self._save(self._settings_with(enabled=False))
        self._error = None
        if not self._helpers_ready():
            self._error = ERR_UNAVAILABLE
            return self.status()
        code = 'AG-' + ''.join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        expires = self._clock() + PAIRING_TTL
        self._pairing = {'code': code, 'expires_at': expires}
        self._pairing_task = asyncio.create_task(self._pair(code, agent_id, expires))
        return self.status()

    @_serialized
    async def cancel_pairing(self):
        await self._cancel_pairing()
        return self.status()

    async def _cancel_pairing(self):
        task, self._pairing_task = self._pairing_task, None
        self._pairing = None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _finish_pairing(self, error):
        self._pairing = None
        self._error = error

    async def _pair(self, code, agent_id, expires):
        bridge = self._bridge_factory(None)
        try:
            chat_id, identity = await self._await_pairing(bridge, code, agent_id, expires)
        except MessagesBridgeError as error:
            self._finish_pairing(ERR_ACCESS if error.code == ERR_ACCESS else ERR_UNAVAILABLE)
            return
        finally:
            await bridge.close()
        if chat_id is None:
            return
        # A new pairing starts with them off. This must be saved, or a restart could turn them on again for the same chat.
        completed = []
        complete = lambda: completed.append(self._complete_pairing(chat_id, agent_id, identity))
        if self._jobs is None:
            complete()
        elif not await self._choose_text_chat(None, complete):
            self._finish_pairing(ERR_SAVE)
            return
        if completed[0]:
            await self._confirm(chat_id)

    async def _await_pairing(self, bridge, code, agent_id, expires):
        """Poll discovery-only until the exact code appears in a self-chat. Returns (chat_id, identity)."""
        await bridge.start()
        while True:
            if self._clock() >= expires:
                self._finish_pairing(ERR_EXPIRED)
                return None, None
            if not self._agent_active(agent_id):
                self._finish_pairing(ERR_REVOKED)
                return None, None
            chat_id = await self._find_pairing_chat(bridge, code)
            if chat_id is not None:
                return chat_id, bridge.database_identity()
            await asyncio.sleep(PAIRING_POLL_SECONDS)

    async def _find_pairing_chat(self, bridge, code):
        expected = f'/agent pair {code}'
        for chat_id in await bridge.list_chats(limit=CHAT_LIST_LIMIT):
            try:
                chat = await bridge.get_chat(chat_id)
                if not is_self_chat(chat):
                    continue
                rows = await bridge.history(chat_id, limit=PAIRING_HISTORY_LIMIT)
            except MessagesBridgeError:
                continue
            if any(row.get('is_from_me') is True and row.get('text') == expected for row in rows):
                return chat_id
        return None

    def _complete_pairing(self, chat_id, agent_id, identity):
        self._pairing = None
        try:
            self._ledger.baseline(str(chat_id), identity, self._clock())
        except MessageLedgerError:
            self._error = ERR_UNAVAILABLE
            return False
        # A new pairing starts with approvals off, so nothing is announced until the owner turns it on again.
        if not self._save({'enabled': False, 'paired': {'chat_id': chat_id, 'agent_id': agent_id}, 'halted': None,
                           'approvals': False}):
            return False
        self._pairings += 1
        self._forget_requests()
        self._error = None
        return True

    async def _confirm(self, chat_id):
        """Best-effort confirmation; the pairing is already saved if this fails."""
        bridge = self._bridge_factory(chat_id)
        try:
            await bridge.start()
            await self._send(bridge, PAIRED_CONFIRMATION)
        except MessagesBridgeError:
            pass
        finally:
            await bridge.close()

    @_serialized
    async def reset_style(self):
        if not self._style.reset():
            # Keep a more important error, such as why the loop halted, on screen.
            self._error = self._error or ERR_STYLE_RESET
        elif self._error == ERR_STYLE_RESET:
            self._error = None
        return self.status()

    @_serialized
    async def unpair(self):
        await self._stop_loop()
        await self._cancel_pairing()
        self._forget_requests()
        if self._jobs is not None:
            await self._choose_text_chat(None)  # without a pairing nothing is sent, and the next one needs this to be saved
        if self._save({'enabled': False, 'paired': None, 'halted': None, 'approvals': False}):
            self._error = None
        else:
            self._stall(self._error)
        return self.status()

    # --- approvals -------------------------------------------------------------

    @_serialized
    async def enable_approvals(self):
        """Announce pending approvals in the paired chat; replies 'approve <code>' or 'deny <code>' decide them."""
        if self._paired() is None:
            self._error = ERR_NOT_PAIRED
            return self.status()
        saved = self._save(self._settings_with(approvals=True))
        self._audit_operator('imessage:approvals-enable', 'operator-settings', 'completed' if saved else 'failed')
        return self.status()

    @_serialized
    async def disable_approvals(self):
        if not self._unreadable and self._settings['approvals']:
            saved = self._save(self._settings_with(approvals=False))
            self._audit_operator('imessage:approvals-disable', 'operator-settings', 'completed' if saved else 'failed')
        return self.status()

    # --- job summaries ---------------------------------------------------------

    @_serialized
    async def enable_summaries(self):
        """Text the owner once when jobs finish. Jobs that finished before this moment are not texted."""
        paired = self._paired()
        if paired is None:
            self._error = ERR_NOT_PAIRED
            return self.status()
        await self._set_summaries(paired['chat_id'], 'imessage:summaries-enable')
        return self.status()

    @_serialized
    async def disable_summaries(self):
        if self._summaries_on():
            await self._set_summaries(None, 'imessage:summaries-disable')
        return self.status()

    async def _set_summaries(self, chat_id, resource):
        if self._jobs is None:
            self._error = ERR_JOBS
            return
        saved = await self._choose_text_chat(chat_id)
        if not saved:
            self._error = ERR_SAVE
        elif self._error == ERR_SAVE:
            self._error = None
        self._audit_operator(resource, 'operator-settings', 'completed' if saved else 'failed')

    # --- enablement ------------------------------------------------------------

    @_serialized
    async def enable(self):
        await self._refresh_model()
        if self._unreadable:
            self._error = ERR_UNREADABLE
            return self.status()
        paired = self._paired()
        if paired is None:
            self._error = ERR_NOT_PAIRED
            return self.status()
        if not self._agent_active(paired['agent_id']):
            self._error = ERR_REVOKED
            return self.status()
        if not self._model_ready():
            self._error = ERR_MODEL
            return self.status()
        if not self._helpers_ready():
            self._error = ERR_UNAVAILABLE
            return self.status()
        try:
            identity = self._database_identity()
            if not self._ledger.is_database_current(str(paired['chat_id']), identity):
                self._error = ERR_STALE
                return self.status()
            # Only messages after this moment are answered; anything sent while disabled is skipped.
            self._ledger.baseline(str(paired['chat_id']), identity, self._clock())
        except MessagesBridgeError as error:
            self._error = ERR_ACCESS if error.code == ERR_ACCESS else ERR_UNAVAILABLE
            return self.status()
        except MessageLedgerError:
            self._error = ERR_UNAVAILABLE
            return self.status()
        if not self._save(self._settings_with(enabled=True, halted=None)):
            return self.status()
        self._error = None
        self._stalled = None
        await self._stop_loop()
        self._start_loop(paired)
        return self.status()

    @_serialized
    async def disable(self):
        await self._stop_loop()
        await self._cancel_pairing()
        if not self._unreadable and self._settings['enabled']:
            if self._save(self._settings_with(enabled=False)):
                # Connection trouble no longer matters. A halt has already turned iMessage off, so its reason stays.
                self._error = self._stalled = None
            else:
                # It has stopped, but is still saved as on and would start again with the broker.
                self._stall(self._error)
        return self.status()

    @_serialized
    async def start(self):
        """Resume the command loop if it was enabled before. Never enables anything."""
        if self._loop_running():
            return
        await self._refresh_model()
        if not self._can_run():
            if not self._unreadable and self._settings['enabled'] and self._paired() is not None:
                # It was on before, so say why it did not come back.
                self._error = ERR_UNAVAILABLE if not self._helpers_ready() else ERR_MODEL
                self._stall(self._error)
            return
        self._start_loop(self._paired())

    @_serialized
    async def stop(self):
        await self._stop_loop()
        await self._cancel_pairing()

    def _start_loop(self, paired):
        self._loop_task = asyncio.create_task(self._run_loop(paired['chat_id'], paired['agent_id']))

    async def _stop_loop(self):
        self._conversation.clear()
        self._agent.forget()
        if self._texted is not None:
            self._texted.forget()
        task, self._loop_task = self._loop_task, None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _halt(self, code):
        self._conversation.clear()
        self._agent.forget()
        if self._texted is not None:
            self._texted.forget()
        if not self._unreadable:
            self._save(self._settings_with(enabled=False, halted=code))
        self._error = code
        self._stall(code)

    async def _settle(self):
        """Clear a lasting problem once the connection has held, so a stream that keeps dropping stays reported."""
        await asyncio.sleep(STABLE_AFTER.total_seconds())
        self._stall(None)

    # --- command loop ----------------------------------------------------------

    async def _run_loop(self, chat_id, agent_id):
        failures = 0
        self._cursor = 0
        while True:
            bridge = None
            connected_at = None
            settle = None
            try:
                bridge = self._bridge_factory(chat_id)
                await bridge.start()
                identity = bridge.database_identity()
                if not self._ledger.is_database_current(str(chat_id), identity):
                    raise _Halt(ERR_STALE)
                await bridge.subscribe(since_rowid=self._cursor)
                self._error = None
                self._connected = True
                if self._stalled == ERR_ACCESS:
                    self._stall(None)  # Connecting at all proves access is back.
                settle = asyncio.create_task(self._settle())
                connected_at = self._clock()
                await self._serve(bridge, chat_id, agent_id, identity)
                # The stream ended without being cancelled: treat it as a failure and restart.
                self._error = ERR_LOOP
            except _Halt as halt:
                self._halt(halt.code)
                return
            except _Restart:
                self._error = ERR_LOOP
            except MessagesBridgeError as error:
                self._error = error.code if error.code in CONNECT_CODES else ERR_LOOP
            except Exception:
                self._error = ERR_LOOP
            finally:
                self._connected = False
                if settle is not None:
                    settle.cancel()
                if bridge is not None:
                    await bridge.close()
            failures = _next_failures(failures, connected_at, self._clock())
            # A single drop usually recovers in seconds. Blocked access does not recover by itself.
            if self._error == ERR_ACCESS or failures >= PROBLEM_AFTER:
                self._stall(self._error)
            delay = min(RETRY_BASE_SECONDS * 2 ** min(failures - 1, 8), RETRY_CAP_SECONDS)
            await asyncio.sleep(delay)

    async def _serve(self, bridge, chat_id, agent_id, identity):
        """Run the reader, the sequential command worker, and the approval announcer until one ends the connection.

        Commands queue behind the worker so a command waiting on an approval cannot block the reader, which must
        keep reading so an 'approve' reply can arrive.
        """
        jobs, answers, stops = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        self._announcing, self._deciding = asyncio.Lock(), asyncio.Lock()
        tasks = {
            asyncio.create_task(self._read(bridge, chat_id, agent_id, identity, jobs, answers, stops)),
            asyncio.create_task(self._work(bridge, agent_id, jobs)),
            asyncio.create_task(self._work(bridge, agent_id, stops)),
            asyncio.create_task(self._announce(bridge)),
            asyncio.create_task(self._summarize(bridge)),
            asyncio.create_task(self._save_answers(bridge, agent_id, answers)),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Commands claimed but never started are skipped, not replayed, so a torn-down loop cannot answer late.
            for queue in (jobs, answers, stops):
                while not queue.empty():
                    message_id, *_, claim = queue.get_nowait()
                    if callable(claim):  # a text without "/agent" that had no turn yet, and no record either
                        continue
                    self._ledger.mark_result(message_id, 'skipped')

    async def _read(self, bridge, chat_id, agent_id, identity, jobs, answers, stops):
        async for event in bridge.messages():
            self._cursor = max(self._cursor, event['rowid'])
            if self._texted is not None and event.get('chat_id') == chat_id and event.get('is_from_me') is True:
                self._texted.seen(event.get('text'), event['date'], str(event.get('guid')))
            command = parse_command(event, chat_id)
            plain = parse_plain(event, chat_id)
            said = command or plain
            if said is not None and self._texted is not None and self._texted.about_something_older(said[3], said[2]):
                continue
            if command is not None:
                if not self._agent_active(agent_id):
                    raise _Halt(ERR_REVOKED)
                message_id, rowid, date, request = command
                if self._ledger.claim(str(chat_id), message_id, date, rowid, database_id=identity):
                    stop = self._texted is not None and self._texted.stops(request)
                    (stops if stop else jobs).put_nowait((message_id, date, request, stop))
                continue
            if plain is not None and self._ledger.is_own(plain[3]):
                continue  # before anything else, so that AgentGate can never approve or answer for the owner
            approval = parse_approval(event, chat_id)
            if approval is not None and self._approvals_on():
                if not self._agent_active(agent_id):
                    raise _Halt(ERR_REVOKED)
                async with self._deciding:
                    await self._approval_reply(bridge, chat_id, identity, approval)
                continue
            answer = parse_answer(event, chat_id)
            if answer is not None and self._may_answer(answer[2]):
                if not self._agent_active(agent_id):
                    raise _Halt(ERR_REVOKED)
                message_id, rowid, date, code, words = answer
                if self._ledger.claim(str(chat_id), message_id, date, rowid, database_id=identity):
                    answers.put_nowait((message_id, date, code, words))  # the jobs file may be busy, and an approval must not wait for it
                continue
            if plain is not None and approval is None and answer is None and plain[3].strip() and self._from_owner(plain[3], plain[2]):
                message_id, rowid, date, words = plain
                claim = partial(self._ledger.claim, str(chat_id), message_id, date, rowid, database_id=identity)
                if self._texted is not None and self._texted.stops(words) and self._fresh(date):
                    if not self._agent_active(agent_id):
                        raise _Halt(ERR_REVOKED)
                    if claim():
                        stops.put_nowait((message_id, date, words, True))
                else:  # what it means can depend on the texts before it, so that is for its turn
                    jobs.put_nowait((message_id, date, words, False, claim))

    async def _save_answers(self, bridge, agent_id, answers):
        """Save the owner's answers to questions of jobs. An answer is only text for the agent and approves nothing."""
        while True:
            message_id, date, code, words = await answers.get()
            verdict = self._answer_limiter.admit(self._clock())
            if verdict != 'accept':
                if verdict == 'notify':
                    await self._notify(bridge, RATE_NOTICE)
                self._ledger.mark_result(message_id, 'skipped')
                continue
            self._ledger.mark_attempted(message_id)
            if not words:
                reply = NO_ANSWER_REPLY
            else:
                try:
                    # It ends by itself: a busy file must not hold up the next connection, which approvals need.
                    saving = asyncio.create_task(self._save_answer(agent_id, date, code, words))
                    self._saving.add(saving)
                    saving.add_done_callback(self._saved)
                    title, problem = await asyncio.shield(saving)
                except JobError as error:
                    reply = str(error)
                except Exception:  # a damaged file too: it must not end the connection, which approvals use as well
                    reply = NOT_SAVED_REPLY
                else:
                    if problem is not None:
                        raise problem
                    if title is None:
                        self._ledger.mark_result(message_id, 'skipped')
                        continue
                    reply = f'Saved your answer for {quoted(title, 80)}.'
            try:
                await self._send(bridge, reply)
            except MessagesBridgeError as error:
                self._ledger.mark_result(message_id, 'failed')
                if error.code in RESTART_CODES:
                    await self._restart_when_quiet()
                continue
            self._ledger.mark_result(message_id, 'sent')

    async def _save_answer(self, agent_id, date, code, words):
        """The job's title, or None if answers do not count now; and what went wrong with logging it."""
        async with self._summary_lock:  # so that none is saved once job texts are off
            if not self._may_answer(date) or not self._agent_active(agent_id):
                return None, None
            title = await _to_the_end(self._jobs.answer_by_code, code, words)
            try:
                self._audit_operator('job:answer', 'imessage-jobs', 'completed')
            except Exception as error:
                return title, error
            return title, None

    def _saved(self, saving):
        self._saving.discard(saving)
        if not saving.cancelled():
            saving.exception()  # seen, in case nobody waits for it any more

    async def _work(self, bridge, agent_id, jobs):
        while True:
            await self._command(bridge, agent_id, *await jobs.get())

    async def _send(self, bridge, text):
        """Everything AgentGate texts goes out here, so that it knows its own words when they come back."""
        saving = asyncio.create_task(asyncio.to_thread(self._ledger.save_sent, self._ledger.note_sent(text)))
        self._saving.add(saving)  # at the same time, as a busy file must not hold up a request for approval
        saving.add_done_callback(self._saved)
        await bridge.send_text(text)

    def _from_owner(self, text, sent):
        """Whether AgentGate did not send this. A go, a cancel or a stop is only about what is open since this start, and what
        AgentGate sent since then is known without the file. So those work when the file does not."""
        return self._ledger.surely_owners(text, sent) or not self._ledger.is_own(text) and (is_go(text) or is_cancel(text) or is_stop(text))

    def _fresh(self, sent):
        return sent > self._clock() - PLAIN_FOR

    def _for_assistant(self, text, sent):
        """Whether a text without "/agent" is clearly a request, or goes on with an open draft. Anything else can be a note to self."""
        if not self._ledger.surely_owners(text, sent):
            return False  # let through for jobs only, see _from_owner
        drafting = self._agent.drafting() and self._draft_since is not None
        if drafting and sent > self._draft_since:
            return True
        # One that was sent before the open draft only arrived late, and does not replace it.
        return bool(asks_for_draft(text) and not drafting or len(text) <= PLAIN_LIMIT and (plain_plan(text) or calendar_plan(text)))

    def _plainly_asked(self, text, sent):
        if self._texted is not None and self._texted.may_answer(text, sent, drafting=self._agent.drafting()):
            return True
        if not self._fresh(sent):
            return False
        if self._for_assistant(text, sent):
            return True
        if self._texted is None:
            return False
        # With a draft open, a job from before it is not taken up, and only a job that is going can be stopped.
        return self._texted.stops(text) if self._agent.drafting() else is_stop(text) or self._texted.plainly_asked(text)

    async def _command(self, bridge, agent_id, message_id, sent, request, only_jobs, claim=None):
        """``claim`` comes with a text without "/agent". A note to self is left alone, without a trace."""
        if claim is not None:
            for _ in range(QUESTION_TRIES):
                if self._texted is None or not self._texted.awaits_question(request):
                    break
                await asyncio.sleep(QUESTION_SECONDS / QUESTION_TRIES)
            if not self._plainly_asked(request, sent):  # before anything that can fail, as a note must not do harm
                return
            if not self._agent_active(agent_id):
                raise _Halt(ERR_REVOKED)
            if not claim():
                return
        verdict = 'accept' if self._texted is not None and self._texted.stops(request) else self._limiter.admit(self._clock())
        if verdict != 'accept':
            if verdict == 'notify':
                await self._notify(bridge, RATE_NOTICE)
            self._ledger.mark_result(message_id, 'skipped')
            return
        self._ledger.mark_attempted(message_id)
        if self._texted is not None and self._agent_active(agent_id):
            reply = await self._texted.reply(request, sent, drafting=self._agent.drafting(), texts_on=self._summaries_on())
            if reply is not None:
                await self._answer_command(bridge, message_id, reply)
                return
        if only_jobs or claim is not None and not self._for_assistant(request, sent):  # a second "go", one that came too late, or a stop for a job that just ended: nothing for the assistant
            self._ledger.mark_result(message_id, 'skipped')
            return
        open_since = self._draft_since if self._agent.drafting() else None
        self._style.observe(request)
        history = self._conversation.text(self._clock())
        command_task = asyncio.current_task()
        def command_active():
            return command_task is not None and not command_task.cancelling() and self._agent_active(agent_id)
        ready = asyncio.Event()
        working = asyncio.create_task(self._say_working(bridge, ready))
        try:
            reply = await self._agent.reply(agent_id, command_active, request, history, self._style.notes())
        except BaseException:
            working.cancel()
            raise
        ready.set()
        await working  # one that is being sent goes out before the answer
        if asks_for_draft(request) or not self._agent.drafting():
            self._draft_since = max(sent, open_since or sent) if self._agent.drafting() else None
        if await self._answer_command(bridge, message_id, reply):
            self._conversation.add(request, self._agent.history_note or reply, self._clock())

    async def _answer_command(self, bridge, message_id, reply) -> bool:
        if is_go(reply) or is_cancel(reply) or is_stop(reply):  # it comes back as a text from the owner, and must not be taken for one
            reply = f'AgentGate says: {reply}'
        try:
            await self._send(bridge, reply)
        except MessagesBridgeError as error:
            # Never resend automatically: the send may or may not have reached the chat.
            self._ledger.mark_result(message_id, 'failed')
            if error.code in RESTART_CODES:
                # The helper's send lane may now be blocked; a fresh helper resumes after this message.
                raise _Restart()
            return False
        self._ledger.mark_result(message_id, 'sent')
        return True

    async def _say_working(self, bridge, ready):
        """Say once that the answer takes a moment, unless it is ready before that."""
        try:
            async with asyncio.timeout(WORKING_AFTER_SECONDS):
                await ready.wait()
            return
        except asyncio.TimeoutError:
            pass
        doing = self._agent.doing or ''
        text = 'Working on your draft…' if doing == 'gmail_reply_draft' else WORKING.get(doing.split('_')[0], 'Working on it…')
        await self._notify(bridge, text)

    async def _announce(self, bridge):
        while True:
            if self._approvals is None:
                await asyncio.sleep(APPROVAL_POLL_SECONDS)
                continue
            self._approvals.arrived.clear()
            while self._approvals_on() and await self._announce_pending(bridge):
                pass  # checked before each text, because it can be turned off while one is being sent
            try:
                async with asyncio.timeout(APPROVAL_POLL_SECONDS):
                    await self._approvals.arrived.wait()
            except asyncio.TimeoutError:
                pass

    def _unannounced(self):
        """The oldest agent request without a text, if any."""
        # Only the oldest few are announced, so a busy agent cannot flood the phone.
        # One that can wait is not worth waking anybody for.
        night = not daytime(self._clock())
        candidates = [request for request in self._approvals.waiting()
                      if request.agent != 'operator' and not (night and request.hold is not None)]
        return next((request for request in candidates[:APPROVAL_ANNOUNCE_LIMIT]
                     if request.request_id not in self._attempted_requests), None)

    async def _announce_pending(self, bridge):
        """Text the oldest unannounced agent request, if any. Each request is attempted once and never retried."""
        async with self._announcing:
            pending = self._unannounced()
            if pending is None:
                return False
            self._attempted_requests.add(pending.request_id)
            text, approvable = announcement(pending, visible_text(pending.agent))
            try:
                await self._send(bridge, text)
            except MessagesBridgeError as error:
                # Like the reply paths: a blocked or uncertain send restarts the helper. Never resend the announcement.
                if error.code in RESTART_CODES:
                    raise _Restart()
                return True
            if approvable:
                self._delivered_requests.add(pending.request_id)
            return True

    # --- job summaries -----------------------------------------------------------

    async def _summarize(self, bridge):
        """A task of its own, so that a slow summary never holds up a request."""
        while True:
            await asyncio.sleep(SUMMARY_SECONDS)
            if self._summaries_on():
                await self._send_summary(bridge)

    async def _send_summary(self, bridge):
        """Text what finished jobs reported, if that is due. Each summary is attempted once and never resent."""
        async with self._summary_lock:
            text = await self._prepare_summary()
        if text is None:
            return
        # No await before the send: a switch turned off after this point comes too late for this text.
        try:
            await self._send(bridge, text)
        except MessagesBridgeError as error:
            if error.code in RESTART_CODES:
                await self._restart_when_quiet()

    async def _restart_when_quiet(self):
        """The restart must not cut off a request that is being texted or answered. The first lock stays held, so
        that no other one starts on this connection; the next connection has locks of its own."""
        await self._announcing.acquire()
        async with self._deciding:
            raise _Restart()

    async def _prepare_summary(self):
        """The text to send now, with its jobs marked as told."""
        job_ids = None
        try:
            night = (None, self._night()) if self._jobs.brief_day() else ()
            due = await _to_the_end(self._jobs.next_summary, *night)
            if due is None or not self._may_summarize():
                return None
            job_ids, text = due
            await _to_the_end(self._jobs.mark_told, job_ids)
        except Exception:
            # A damaged file must not end the connection, which approvals use as well. With a busy one the next round finds
            # the same jobs, and without the mark a text could be sent twice.
            return None
        except asyncio.CancelledError:
            if job_ids is not None:  # stopped before it was sent, so these jobs are still to be told
                await _to_the_end(self._jobs.not_told, job_ids)
            raise
        if self._may_summarize() and self._jobs.on_time(job_ids):
            return text or None  # a morning with nothing to tell
        await _to_the_end(self._jobs.not_told, job_ids)  # turned off, a request came, or night fell or the morning ended while it was saved
        return None

    def _night(self):
        waiting = self._approvals.waiting() if self._approvals is not None else []
        return Night(sum(request.agent != 'operator' for request in waiting), self._audit)

    def _may_summarize(self):
        return self._summaries_on() and not self._turning_off and not (self._approvals_on() and self._unannounced())

    async def _approval_reply(self, bridge, chat_id, identity, approval):
        message_id, rowid, date, verb, code = approval
        if not self._ledger.claim(str(chat_id), message_id, date, rowid, database_id=identity):
            return
        verdict = self._approval_limiter.admit(self._clock())
        if verdict != 'accept':
            if verdict == 'notify':
                await self._notify(bridge, RATE_NOTICE)
            self._ledger.mark_result(message_id, 'skipped')
            return
        self._ledger.mark_attempted(message_id)
        pending = next((request for request in self._approvals.waiting()
                        if request.request_id in self._delivered_requests
                        and hmac.compare_digest(request.approval_code.lower(), code)), None)
        approved = verb == 'approve'
        if pending is None or not self._approvals.resolve(pending, approved):
            reply = NO_MATCH_REPLY
        else:
            self._audit_operator(pending.credential, 'imessage-approval', 'approved' if approved else 'denied')
            reply = APPROVED_REPLY if approved else DENIED_REPLY
        try:
            await self._send(bridge, reply)
        except MessagesBridgeError as error:
            self._ledger.mark_result(message_id, 'failed')
            if error.code in RESTART_CODES:
                raise _Restart()
            return
        self._ledger.mark_result(message_id, 'sent')

    async def _notify(self, bridge, text):
        try:
            await self._send(bridge, text)
        except MessagesBridgeError:
            pass
