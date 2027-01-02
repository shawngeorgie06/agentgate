"""Click through the operator app in a real browser, against the real broker and sample data.

Skipped when Playwright's Chromium is not installed. CI sets AGENTGATE_REQUIRE_BROWSER so they cannot be skipped there.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import os
import re
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx2 as httpx
import pytest
import uvicorn

from broker import state
from broker.agent_registry import AgentRegistry
from broker.dashboard import create_dashboard
from broker.grants import TemporaryGrants
from broker.http_auth import create_token_file, token_verifier
from broker.jobs import Jobs
from broker.mcp_server import build_mcp
from broker.notifier import NotifierError
from broker.policy_engine import PolicyEngine
from tests.test_gmail import FakeService, make_tools, pending

REQUIRED = bool(os.environ.get('AGENTGATE_REQUIRE_BROWSER'))
try:
    from playwright.async_api import Error as BrowserError, async_playwright, expect
except ImportError:
    if REQUIRED:
        raise
    pytest.skip('Playwright is not installed', allow_module_level=True)

KEY = 'operator-secret-credential'


@asynccontextmanager
async def opened_app(tmp_path, *, key=KEY, width=1280, notifier=None, fragment=''):
    broker, gmail, _, tools = make_tools(tmp_path)
    broker.agent_registry = AgentRegistry(tmp_path / 'agents.sqlite3')
    broker.agent_registry.register('local-agent')
    broker.temporary_grants = TemporaryGrants(broker.agent_registry)
    broker.notifier = notifier
    create_token_file(str(tmp_path / 'agent-token'))
    mcp = build_mcp(broker, auth=token_verifier(str(tmp_path / 'agent-token')), gmail_tools=tools,
                    trusted_agent='local-agent')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        url = f'http://127.0.0.1:{listener.getsockname()[1]}/app'
        server = uvicorn.Server(uvicorn.Config(create_dashboard(mcp.http_app(path='/mcp'), broker, tools, KEY),
                                               lifespan='on', log_level='error', timeout_graceful_shutdown=1))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with async_playwright() as playwright:
                try:
                    browser = await playwright.chromium.launch()
                except BrowserError as error:
                    # Any other failure to start is a real problem, not a missing browser.
                    if REQUIRED or "Executable doesn't exist" not in str(error):
                        raise
                    pytest.skip('Chromium is not installed: run "playwright install chromium"')
                page = await browser.new_page(viewport={'width': width, 'height': 900})
                page.set_default_timeout(8000)
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                await page.goto(url + (f'#key={key}{fragment}' if key else ''))
                yield SimpleNamespace(page=page, broker=broker, gmail=gmail, tools=tools)
                assert errors == []
                await browser.close()
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)


def sends(gmail):
    return [call for call in gmail.calls if call[1] == 'send']


@pytest.mark.parametrize('button, sent', [('Approve send', 1), ('Reject', 0)])
async def test_email_is_sent_only_after_clicking_approve(tmp_path, button, sent):
    async with opened_app(tmp_path) as app:
        request = asyncio.create_task(app.tools.send_draft('local-agent', 'draft-1'))
        await pending(app.broker)
        await app.page.click('[data-view=approvals]')
        card = app.page.locator('#approval-card')
        for text in ('Test subject', 'recipient@example.test', 'Hello!', 'local-agent'):
            await expect(card).to_contain_text(text)
        await expect(app.page.locator('#approval-badge')).to_have_text('1')
        assert sends(app.gmail) == []
        await card.get_by_role('button', name=button).click()
        result = await asyncio.wait_for(request, 8)
        assert result['ok'] is bool(sent) and len(sends(app.gmail)) == sent
        await expect(card).to_contain_text('All clear')


@pytest.mark.parametrize('width', [1280, 420])
async def test_comment_approval_shows_the_whole_text_and_names_hidden_characters(tmp_path, width):
    body = 'Looks good\u202e <b>not bold</b>\n\n' + 'word ' * 400 + 'the end'
    review = {'comment': {'account': 'octocat', 'owner': 'octo', 'repo': 'demo', 'number': 7,
                          'url': 'https://github.com/octo/demo/issues/7', 'body': body}}
    async with opened_app(tmp_path, width=width) as app:
        request = asyncio.create_task(app.broker.approvals.submit('local-agent', 'github:write', 30, json.dumps(review)))
        await app.page.click('[data-view=approvals]')
        card = app.page.locator('#approval-card')
        await expect(card.get_by_role('heading')).to_have_text('Comment on octo/demo #7')
        await expect(card).to_contain_text('octocat')
        assert await card.locator('.request-details').text_content() == body.replace('\u202e', '[U+202E]')
        await card.get_by_role('button', name='Approve comment').click()
        assert await asyncio.wait_for(request, 8) is True


@pytest.mark.parametrize('width', [1280, 390])
async def test_a_calendar_change_shows_what_is_there_now_and_what_would_be(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        card = app.page.locator('#approval-card')
        now = {'summary': 'Dentist', 'start': {'dateTime': '2026-11-20T14:00:00Z', 'timeZone': 'America/New_York'},
               'end': {'dateTime': '2026-11-20T15:00:00Z', 'timeZone': 'Mars/Base'}, 'location': 'Main St', 'description': 'Bring\u202e forms', 'one_of_a_series': True,
               'video_call': True, 'attachments': ['notes.pdf']}
        common = {'account': 'me@example.test', 'calendar_id': 'primary', 'event_id': 'event12345'}
        change = {'start': {'date': '2026-11-21', 'dateTime': None, 'timeZone': None},
                  'end': {'date': '2026-11-22', 'dateTime': None, 'timeZone': None}, 'location': ''}
        ask = lambda extra: asyncio.create_task(app.broker.approvals.submit('local-agent', 'calendar:write', 60, json.dumps({**common, **extra}), True))
        asked = ask({'change_event': {'now': now, 'change': change}})
        await expect(card.locator('h2')).to_have_text('Change event: Dentist')
        for words in ('9:00 AM EST · America/New_York', '2026-11-20T15:00:00Z · Mars/Base', 'me@example.test', 'This date only', '2026-11-21 (all day)', 'Before 2026-11-22 (all day)', 'Main St', 'Location will be', 'event12345', 'a video call', 'notes.pdf', 'Anyone who can see this calendar', 'Bring[U+202E] forms'):
            await expect(card).to_contain_text(words)
        assert await card.locator('.changed').count() == 3
        assert await app.page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await card.get_by_role('button', name='Approve change').click()
        assert await asked is True
        asked = ask({'cancel_event': now})
        await expect(card.locator('h2')).to_have_text('Cancel event: Dentist')
        await expect(card).to_contain_text('Bring[U+202E] forms')
        await card.get_by_role('button', name='Reject').click()
        assert await asked is False
        asked = ask({'answer_event': {'now': {**now, 'organizer': 'boss@example.test', 'organizer_name': 'Boss\u202e', 'guests': 12},
                                      'attendee': {'email': 'alias@example.test', 'displayName': 'Sam\u202e', 'comment': 'Late', 'additionalGuests': 2},
                                      'answered': 'needsAction', 'answer': 'declined'}})
        await expect(card.locator('h2')).to_have_text('Answer No to: Dentist')
        for words in ('boss@example.test', 'Boss[U+202E]', '12', 'alias@example.test', 'Sam[U+202E]', 'Late', '2 more', 'None yet', 'This date only',
                      'Main St', 'Bring[U+202E] forms', 'Your answer goes to the organizer'):
            await expect(card).to_contain_text(words)
        assert (await card.locator('.changed').text_content()).endswith('No')
        assert await app.page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await card.get_by_role('button', name='Approve answer').click()
        assert await asked is True


@pytest.mark.parametrize('width', [1280, 390])
async def test_a_new_event_shows_everything_in_it_and_everyone_invited(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        card = app.page.locator('#approval-card')
        event = {'summary': 'Lunch\u202e', 'start': {'dateTime': '2026-11-20T12:00:00-05:00', 'timeZone': 'America/New_York'},
                 'end': {'dateTime': '2026-11-20T13:00:00-05:00', 'timeZone': 'America/New_York'}, 'location': 'Main St',
                 'description': '<a href="https://example.test">Menu</a>', 'reminders': {'useDefault': False}}
        guests = [{'email': f'{"long-name-" * 5}{n}@mail.example.test'} for n in range(20)]
        ask = lambda event, calendar='primary': asyncio.create_task(app.broker.approvals.submit('local-agent', 'calendar:write', 60, json.dumps(
            {'account': 'me@example.test', 'calendar_id': calendar, 'event': event}), True))
        asked = ask({**event, 'attendees': guests})
        await expect(card.locator('h2')).to_have_text('Invite 20 guests to “Lunch[U+202E]”')
        for words in ('me@example.test', 'primary', '12:00 PM EST · America/New_York', '1:00 PM EST', 'Main St', '<a href="https://example.test">Menu</a>',
                      *(guest['email'] for guest in guests), 'Google will email an invitation'):
            await expect(card).to_contain_text(words)
        assert await app.page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await card.get_by_role('button', name='Approve and invite').click()
        assert await asked is True
        asked = ask({**event, 'start': {'date': '2026-11-20', 'timeZone': 'America/New_York'}, 'end': {'dateTime': '2026-11-20T13:00:00+05:30:15'}})
        for words in ('2026-11-20 (all day) · America/New_York', '2026-11-20T13:00:00+05:30:15'):
            await expect(card).to_contain_text(words)
        await card.get_by_role('button', name='Reject').click()
        assert await asked is False
        asked = ask({**event, 'start': {'dateTime': '1900-01-01T12:00:00+00:00', 'timeZone': 'Europe/Paris'}}, 'team\u200b@example.test')
        for words in ('1900-01-01T12:00:00+00:00 · Europe/Paris', 'team[U+200B]@example.test'):
            await expect(card).to_contain_text(words)
        await card.get_by_role('button', name='Reject').click()
        assert await asked is False
        asked = ask(event)
        await expect(card.locator('h2')).to_have_text('New event: “Lunch[U+202E]”')
        await expect(card).to_contain_text('Nobody is invited')
        await card.get_by_role('button', name='Approve event').click()
        assert await asked is True


@pytest.mark.parametrize('answered_in', ['another place', 'this page', 'this page during a status check'])
async def test_a_click_cannot_land_on_a_request_that_just_replaced_another(tmp_path, answered_in):
    async with opened_app(tmp_path) as app:
        first = asyncio.create_task(app.broker.approvals.submit('local-agent', 'first-key', 30))
        second = asyncio.create_task(app.broker.approvals.submit('local-agent', 'second-key', 30))
        await app.page.click('[data-view=approvals]')
        card = app.page.locator('#approval-card')
        await expect(card).to_contain_text('first-key')
        # Record the button's state the moment the second request appears.
        await app.page.evaluate('''() => {
          new MutationObserver((_, observer) => {
            const card = document.getElementById('approval-card');
            if (!card.textContent.includes('second-key')) return;
            window.disabledAtFirst = [...card.querySelectorAll('.actions button')].map(b => b.disabled);
            const shownAt = performance.now();
            card.addEventListener('click', () => { window.answerableAfter = performance.now() - shownAt; }, true);
            observer.disconnect();
          }).observe(document.getElementById('approval-card'), {childList: true});
        }''')
        if answered_in == 'another place':
            app.broker.approvals.resolve(app.broker.approvals.get_pending(), False)
        elif answered_in == 'this page':
            await card.get_by_role('button', name='Reject').click()
        else:
            # Hold one status check open while the first request is answered, then let it report the second.
            held, release = asyncio.Event(), asyncio.Event()

            async def hold(route):
                held.set()
                await release.wait()
                await route.continue_()
            await app.page.route('**/api/status*', hold)
            await asyncio.wait_for(held.wait(), 8)
            await card.get_by_role('button', name='Reject').click()
            await expect(app.page.locator('#notice')).to_contain_text('Request rejected')
            release.set()
        await expect(card).to_contain_text('second-key')
        assert await app.page.evaluate('window.disabledAtFirst') == [True, True]
        await card.get_by_role('button', name='Approve access').click()  # waits until it is enabled
        assert await asyncio.wait_for(asyncio.gather(first, second), 8) == [False, True]
        assert await app.page.evaluate('window.answerableAfter') >= 950


async def test_a_request_gets_one_answer_even_after_looking_at_another(tmp_path):
    async with opened_app(tmp_path) as app:
        page, card = app.page, app.page.locator('#approval-card')
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', name, 60)) for name in ('first-key', 'second-key')]
        tabs, sent, release = page.locator('#queue button'), [], asyncio.Event()

        async def hold(route):
            sent.append(route.request.post_data_json)
            await release.wait()
            await route.continue_()
        await page.route('**/api/approval', hold)
        await expect(card).to_contain_text('first-key')
        await card.get_by_role('button', name='Approve access').click()
        await tabs.nth(1).click()
        await expect(card).to_contain_text('second-key')
        await tabs.nth(0).click()
        await expect(card).to_contain_text('first-key')
        await page.wait_for_timeout(1300)  # longer than buttons are held after a change
        for button in await card.locator('.actions button').all():
            await expect(button).to_be_disabled()
        await tabs.nth(1).click()
        await expect(card).to_contain_text('second-key')
        release.set()
        assert await asyncio.wait_for(waiting[0], 8) is True
        await expect(tabs).to_have_count(1)
        # The one that was opened meanwhile is still there, and can be answered.
        await expect(card).to_contain_text('second-key')
        await card.get_by_role('button', name='Reject').click()
        assert await asyncio.wait_for(waiting[1], 8) is False
        assert [item['approved'] for item in sent] == [True, False]


async def test_a_late_status_does_not_let_a_request_be_answered_again(tmp_path):
    async with opened_app(tmp_path) as app:
        page, card = app.page, app.page.locator('#approval-card')
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'a-key', 60))
        await expect(card).to_contain_text('a-key')
        held, release, answers = asyncio.Event(), asyncio.Event(), []

        async def late(route):
            response = await route.fetch()  # from before the answer
            held.set()
            await release.wait()
            await route.fulfill(response=response)
        page.on('request', lambda request: answers.append(request) if request.url.endswith('/api/approval') else None)
        await page.route('**/api/status*', late, times=1)
        await asyncio.wait_for(held.wait(), 8)
        await page.evaluate('''() => { window.enabled = 0; new MutationObserver(() => {
          if (window.answered && document.querySelector('#approval-card .actions button:enabled')) window.enabled++;
        }).observe(document.getElementById('approval-card'), {childList: true, subtree: true, attributes: true}); }''')
        await card.get_by_role('button', name='Approve access').click()
        assert await asyncio.wait_for(waiting, 8) is True
        await expect(page.locator('#notice')).to_contain_text('Approved')
        await page.evaluate('window.answered = true')
        release.set()
        await expect(card).to_contain_text('All clear')
        assert await page.evaluate('window.enabled') == 0
        assert len(answers) == 1


@pytest.mark.parametrize('failure', ['refused', 'stuck'])
async def test_an_answer_that_failed_can_be_given_again(tmp_path, failure):
    async with opened_app(tmp_path) as app:
        page, card = app.page, app.page.locator('#approval-card')
        await page.evaluate('() => { const real = AbortSignal.timeout; AbortSignal.timeout = time => real.call(AbortSignal, time === 15000 ? 1500 : time); }')
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'a-key', 60))
        await page.route('**/api/approval', lambda route: route.abort() if failure == 'refused' else asyncio.sleep(0), times=1)
        await expect(card).to_contain_text('a-key')
        await page.route('**/api/status*', lambda route: asyncio.sleep(0))  # no status check helps
        await card.get_by_role('button', name='Approve access').click()
        await expect(page.locator('#notice')).to_be_visible()
        await card.get_by_role('button', name='Approve access').click()
        assert await asyncio.wait_for(waiting, 8) is True


@pytest.mark.parametrize('width', [1280, 390])
async def test_a_request_that_replaces_another_is_shown_from_its_start(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', name, 60, json.dumps({'lines': ['text'] * 200}))) for name in ('first-key', 'second-key')]
        card = app.page.locator('#approval-card')
        await expect(card).to_contain_text('first-key')
        await card.get_by_role('button', name='Approve access').scroll_into_view_if_needed()
        await expect(card.locator('h2')).not_to_be_in_viewport()
        app.broker.approvals.resolve(app.broker.approvals.get_pending(), False)
        await expect(card).to_contain_text('second-key')
        await expect(card.locator('h2')).to_be_in_viewport()
        await expect(card.get_by_role('button', name='Approve access')).not_to_be_in_viewport()
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)


async def test_the_focus_moves_on_when_its_button_goes_away(tmp_path):
    async with opened_app(tmp_path) as app:
        page, card = app.page, app.page.locator('#approval-card')
        asks = [asyncio.create_task(app.broker.approvals.submit('local-agent', name)) for name in ('first-key', 'second-key')]
        for ask in asks:
            reject = card.get_by_role('button', name='Reject')
            await expect(reject).to_be_enabled()
            await reject.press('Enter')
            assert await ask is False
            # The next request, or the words that nothing is left. Never one of its buttons.
            await expect(card.locator('h2, .empty')).to_be_focused()
        await expect(card.locator('.empty')).to_be_focused()
        await page.click('[data-view=agents]')
        await page.locator('.agent-card').get_by_role('button', name='Remove access').press('Enter')
        await page.locator('#confirm-revoke').press('Enter')
        await expect(page.locator('#agents-view h2').first).to_be_focused()


async def test_the_focus_follows_a_confirmation_that_opens_on_the_page(tmp_path):
    async with opened_app(tmp_path) as app:
        page = app.page
        await page.route('**/api/imessage', lambda route: route.fulfill(json={'ok': True, 'data': {
            'available': True, 'enabled': False, 'paired': True, 'running': False, 'approvals': False, 'connected': False,
            'agent': {'id': 'local-agent', 'name': 'local-agent'}, 'model': {'available': True}, 'pairing': None, 'recent': [],
            'style': {'messages': 0, 'learning': True, 'needed': 5}, 'error': None, 'grant_path': None}}))
        await page.click('[data-view=agents]')
        await page.click('[data-view=imessage]')
        await page.get_by_role('button', name='Unpair…').press('Enter')
        await expect(page.locator('.imessage-confirm')).to_be_focused()
        await page.get_by_role('button', name='Keep paired').press('Enter')
        await expect(page.get_by_role('button', name='Unpair…')).to_be_focused()
        # Anything else that is only hidden leaves the focus on the heading.
        await page.evaluate("document.activeElement.parentElement.hidden = true")
        await expect(page.locator('#imessage-view h2')).to_be_focused()


async def test_an_expired_request_leaves_the_screen(tmp_path):
    async with opened_app(tmp_path) as app:
        await app.page.click('[data-view=approvals]')
        card = app.page.locator('#approval-card')
        await expect(card).to_contain_text('All clear')
        request = asyncio.create_task(app.broker.approvals.submit('local-agent', 'short-lived', 6))
        await expect(card).to_contain_text('Expires if unanswered')
        with pytest.raises(asyncio.TimeoutError):
            await request
        await expect(card).to_contain_text('All clear')
        await expect(card.get_by_role('button')).to_have_count(0)


async def test_mode_button_switches_and_cancels_waiting_requests(tmp_path):
    async with opened_app(tmp_path) as app:
        label = app.page.locator('#mode-label')
        await expect(label).to_have_text('Agents follow your saved permissions')
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'some-key', 30))
        await expect(app.page.locator('#approval-badge')).to_have_text('1')
        await app.page.click('[data-view=agents]')
        await app.page.click('#mode-button')
        await expect(label).to_have_text('Agents ask you every time')
        assert await asyncio.wait_for(waiting, 8) is False
        assert state.read_mode(app.broker.config.state_path) == 'manual'


async def test_permissions_change_only_after_the_review_is_confirmed(tmp_path):
    async with opened_app(tmp_path) as app:
        page, policies = app.page, app.broker.config.policies_path
        before = open(policies, 'rb').read()
        await page.click('[data-view=agents]')
        await page.click('[data-view=permissions]')
        view = page.locator('#permissions-view')
        await view.get_by_role('radio', name='GitHub').check()
        read = view.get_by_role('group', name='Read repositories, files, issues and pull requests')
        write = view.get_by_role('group', name='Create issues and comments')
        # Writes can never be allowed without asking.
        await expect(write.get_by_role('radio')).to_have_count(2)
        await read.get_by_role('radio', name='Allow').check()
        await write.get_by_role('radio', name='Never').check()
        save, dialog = view.get_by_role('button', name='Review changes'), view.locator('dialog')
        await save.click()
        await expect(dialog).to_contain_text('local-agent and GitHub, at all times')
        await expect(dialog).to_contain_text('come before every earlier rule for local-agent and GitHub, even one that says never')
        assert await dialog.locator('dt, dd').all_text_contents() == [
            'Read repositories, files, issues and pull requests', 'Allow', 'Create issues and comments', 'Never']
        await dialog.get_by_role('button', name='Cancel').click()
        assert open(policies, 'rb').read() == before
        await save.click()
        await dialog.get_by_role('button', name='Save permissions').click()
        await expect(page.locator('#notice')).to_contain_text('Permissions saved')
        assert app.broker.engine.evaluate('local-agent', 'github:read').auto_approve is True
        write = app.broker.engine.evaluate('local-agent', 'github:write')
        assert not write.auto_approve and not write.escalate


async def test_an_agent_is_added_and_described_in_plain_words(tmp_path):
    async with opened_app(tmp_path) as app:
        page = app.page
        await page.click('[data-view=agents]')
        first = page.locator('.agent-card', has_text='local-agent')
        await expect(first).to_contain_text('Read Gmail, work on Gmail drafts')
        await page.click('#agent-register summary')
        await page.fill('#agent-form [name=name]', 'research-helper')
        await page.select_option('#agent-form [name=ttl_hours]', '24')
        await page.get_by_role('button', name='Add agent').click()
        await expect(page.locator('#registration-result')).to_contain_text('research-helper')
        card = page.locator('.agent-card', has_text='research-helper')
        await expect(card).to_be_visible()
        agent = next(row for row in app.broker.agent_registry.list_agents() if row['name'] == 'research-helper')
        assert (datetime.datetime.fromisoformat(agent['expires_at']) - datetime.datetime.fromisoformat(agent['created_at'])).days == 1
        # Its button opens the permissions of that agent, not of the first one.
        await card.get_by_role('button', name='Permissions').press('Enter')
        await expect(page.locator('#permissions-view [name=agent]')).to_have_value(agent['id'])
        await expect(page.locator('#permissions-view h2').first).to_be_focused()
        await page.click('[data-view=agents]')
        await card.get_by_role('button', name='Remove access').click()
        await page.click('#confirm-revoke')
        await page.get_by_text('1 without access').click()
        await expect(page.locator('.past .agent-card')).to_contain_text('Removed')
        await expect(page.locator('.past .agent-card').get_by_role('button')).to_have_count(0)


@pytest.mark.parametrize('width', [1280, 390])  # a phone has no room for the map there
async def test_the_agents_page_follows_a_change_of_mode(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        await app.page.click('[data-view=agents]')
        card = app.page.locator('.agent-card')
        await expect(card.locator('.detail-value').first).to_contain_text('Read Gmail')
        await app.page.click('#mode-button')
        await expect(card.locator('.detail-value').first).to_have_text('Nothing')
        await expect(card.locator('.detail-value').nth(1)).to_contain_text('Read Gmail')
        await app.page.click('#mode-button')
        await expect(card.locator('.detail-value').first).to_contain_text('Read Gmail')


async def test_temporary_access_is_granted_and_revoked(tmp_path):
    async with opened_app(tmp_path) as app:
        page, view = app.page, app.page.locator('#grants-view')
        agent_id = app.broker.agent_registry.list_agents()[0]['id']
        await page.click('[data-view=agents]')
        await page.click('[data-view=grants]')
        await view.locator('[name=resource]').select_option('github:write')
        # Writes can never be granted without asking.
        assert await view.locator('[name=permission] option').all_text_contents() == ['Ask me each time']
        await view.locator('[name=resource]').select_option('github:read')
        await view.locator('[name=permission]').select_option('allow')
        await expect(view).to_contain_text('still asks while you have agents ask you every time')
        await view.get_by_role('button', name='Review').click()
        await expect(view.locator('dialog')).to_contain_text('Without asking, unless agents ask you every time')
        assert app.broker.temporary_grants.active_grant(agent_id, 'github:read') is None
        await view.locator('dialog .primary').click()
        revoke = view.get_by_role('button', name='End now')
        await expect(revoke).to_be_visible()
        assert app.broker.temporary_grants.active_grant(agent_id, 'github:read') is not None
        await revoke.click()
        await view.get_by_role('button', name='End access').click()
        await expect(revoke).to_have_count(0)
        assert app.broker.temporary_grants.active_grant(agent_id, 'github:read') is None


@pytest.mark.parametrize('key', [None, 'wrong-key'])
async def test_without_the_right_key_nothing_is_shown(tmp_path, key):
    async with opened_app(tmp_path, key=key) as app:
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'private-name', 30))
        await expect(app.page.locator('#notice')).to_be_visible()
        await app.page.wait_for_timeout(1500)
        assert 'private-name' not in await app.page.content()
        assert app.page.url.endswith('/app')  # the key never stays in the address
        waiting.cancel()


async def test_what_is_on_the_sheet_keeps_its_place_while_the_sheet_shrinks(tmp_path):
    notifier = SimpleNamespace(status=lambda: {'enabled': False, 'problem': None})
    async with opened_app(tmp_path, notifier=notifier, fragment='&view=approvals') as app:
        button = app.page.locator('#notify-button')
        await expect(button).to_have_text('Turn on Mac notifications')
        await app.page.locator('[data-view=activity]').first.click()
        await expect(button).to_be_hidden()
        assert await app.page.evaluate('''() => new Promise(done => {
          const before = document.getElementById('panel').offsetHeight, places = new Set(); let moving = 0;
          document.querySelector('[data-view=approvals]').click();
          const look = () => {
            const box = document.getElementById('notify-button').getBoundingClientRect(); places.add(Math.round(box.y));
            if (document.getElementById('panel').getAnimations().length) { moving++; requestAnimationFrame(look); }
            else done([moving > 0, places.size, document.getElementById('panel').offsetHeight < before]);
          }; look(); })''') == [True, 1, True]


async def test_mac_notifications_are_switched_in_approvals_and_problems_are_shown(tmp_path):
    class Notifier:
        value, refuse, ask = {'enabled': False, 'problem': None}, True, True

        def status(self):
            return self.value

        async def enable(self):
            if self.refuse:
                self.value = {'enabled': False, 'problem': 'macOS is blocking them.'}
                raise NotifierError('macOS is blocking them.')
            if self.ask:
                self.value = {'enabled': False, 'asking': True, 'problem': 'macOS is asking you.'}
                return self.value
            self.value = {'enabled': True, 'problem': None}
            return self.value

        async def disable(self):
            self.value = {'enabled': False, 'problem': None}
            return self.value

    notifier = Notifier()
    # A click on a notification opens the page straight at Approvals.
    async with opened_app(tmp_path, notifier=notifier, fragment='&view=approvals') as app:
        button, notice = app.page.locator('#notify-button'), app.page.locator('#notice')
        await expect(button).to_have_text('Turn on Mac notifications')
        # How to answer macOS is there before it asks, and gives way to what is wrong.
        how, problem = app.page.locator('#notify-how'), app.page.locator('#notify-problem')
        await expect(how).to_be_visible()
        await expect(how).to_contain_text('Options, then Allow')
        await button.click()
        await expect(notice).to_have_text('macOS is blocking them.')
        await expect(button).to_have_text('Turn on Mac notifications')
        await expect(problem).to_have_text('macOS is blocking them.')
        await expect(how).to_be_hidden()
        # The same refusal again must still look like something happened.
        await app.page.evaluate('''() => { window.said = []; new MutationObserver(() => said.push(document.querySelector('#notice').textContent))
          .observe(document.querySelector('#notice'), {childList: true}); }''')
        await button.click()
        await expect(button).to_be_enabled()
        assert await app.page.evaluate('said') == ['Asking macOS…', 'macOS is blocking them.']
        # Only the answer is held back, never the request: the page may be closed or reloaded meanwhile.
        await app.page.evaluate('''() => { const send = window.fetch; window.fetch = (...all) => {
          if (String(all[0]).includes('mac-notifications')) window.sent = document.querySelector('#notice').textContent;
          return send(...all); }; }''')
        await button.click()
        await expect(button).to_be_enabled()
        assert await app.page.evaluate('sent') == 'macOS is blocking them.'  # before the page said that it asks
        notifier.refuse = False
        await button.click()
        await expect(notice).to_have_text('macOS is asking you.')
        await expect(app.page.locator('#notify-problem')).to_have_text('macOS is asking you.')
        await expect(app.page.locator('#notify-how')).to_be_hidden()
        await expect(button).to_have_text('Cancel Mac notifications')
        await button.click()
        await expect(notice).to_have_text('Mac notifications are off.')
        await expect(button).to_have_text('Turn on Mac notifications')
        await button.click()
        await expect(button).to_have_text('Cancel Mac notifications')
        # The owner answers macOS later: the page follows without another click.
        notifier.value = {'enabled': True, 'problem': None}
        await expect(button).to_have_text('Turn off Mac notifications')
        await expect(notice).to_contain_text('even when this page is closed')
        await button.click()
        await expect(notice).to_have_text('Mac notifications are off.')
        notifier.ask = False
        await button.click()
        await expect(button).to_have_text('Turn off Mac notifications')
        notifier.value = {'enabled': True, 'problem': 'Allow them in System Settings.'}
        await expect(app.page.locator('#notify-problem')).to_have_text('Allow them in System Settings.')
        await button.click()
        await expect(button).to_have_text('Turn on Mac notifications')
        await expect(app.page.locator('#notify-problem')).to_be_hidden()


async def test_mac_notifications_replace_the_ones_the_browser_shows(tmp_path):
    notifier = SimpleNamespace(value=None)
    notifier.status = lambda: notifier.value
    async with opened_app(tmp_path, notifier=notifier) as app:
        await app.page.evaluate("""() => {
          window.open_cards = 0;
          window.Notification = class { static permission = 'granted';
            constructor() { window.open_cards++; } close() { window.open_cards--; } };
          document.hasFocus = () => false;
          localStorage.setItem('agentgate-notify', 'on');
        }""")

        async def cards(count):
            async with asyncio.timeout(8):
                while await app.page.evaluate('window.open_cards') != count:
                    await asyncio.sleep(0.05)
        request = asyncio.create_task(app.broker.approvals.submit('local-agent', 'some-key', 30))
        await cards(1)
        # With the Mac app installed, the browser's own can still be turned off.
        button = app.page.locator('#notify-button')
        notifier.value = {'enabled': False, 'problem': None}
        await app.page.click('[data-view=approvals]')
        await expect(button).to_have_text('Turn off desktop notifications')
        await button.click()
        await expect(button).to_have_text('Turn on Mac notifications')
        assert await app.page.evaluate("localStorage.getItem('agentgate-notify')") == 'off'
        await app.page.evaluate("localStorage.setItem('agentgate-notify', 'on')")
        notifier.value = {'enabled': True, 'problem': None}
        await cards(0)
        assert await app.page.evaluate("localStorage.getItem('agentgate-notify')") == 'off'
        app.broker.approvals.resolve(app.broker.approvals.get_pending(), False)
        await request


async def test_the_broker_proves_who_it_is_with_its_real_port(tmp_path):
    async with opened_app(tmp_path) as app:
        port, nonce = int(app.page.url.split(':')[2].split('/')[0]), 'ab' * 16
        async with httpx.AsyncClient() as client:
            # A program on another port that passes the question on gets an answer for this port, which is refused.
            reply = await client.get(f'http://127.0.0.1:{port}/api/identity?nonce={nonce}', headers={'Host': '127.0.0.1:9999'})
        code = reply.json()['code']
        proof = hmac.new(KEY.encode(), f'agentgate-identity:{port}:{nonce}:{code}'.encode(), hashlib.sha256).hexdigest()
        assert reply.json() == {'ok': True, 'code': code, 'proof': proof}


async def test_a_notification_opens_the_page_once_without_the_key(tmp_path):
    async with opened_app(tmp_path, key=None) as app:
        port = int(app.page.url.split(':')[2].split('/')[0])
        base = f'http://127.0.0.1:{port}'
        async with httpx.AsyncClient() as client:
            code = (await client.get(f'{base}/api/identity', params={'nonce': 'cd' * 16})).json()['code']
            proof = hmac.new(KEY.encode(), f'agentgate-open:{port}:{code}'.encode(), hashlib.sha256).hexdigest()
            link = f'{base}/app#open={code}.{proof}&view=approvals'
            await app.page.goto('about:blank')
            await app.page.goto(link)
            await expect(app.page.locator('#approvals-view')).to_be_visible()
            await expect(app.page.locator('#approval-card')).to_contain_text('All clear')  # only loaded with the key
            await expect(app.page.locator('#notice')).to_be_hidden()
            assert app.page.url == f'{base}/app'
            assert await app.page.evaluate("sessionStorage.getItem('agentgate-operator')") == KEY
            # The same link again opens nothing in a window without the key.
            other = await (await app.page.context.browser.new_context()).new_page()
            await other.goto(link)
            await expect(other.locator('#notice')).to_contain_text('This window is locked')
            assert await other.evaluate("sessionStorage.getItem('agentgate-operator')") is None
            assert (await client.post(f'{base}/api/open', headers={'X-AgentGate-Open': f'{code}.{proof}'})).status_code == 401


async def test_an_old_status_does_not_undo_a_click_on_mac_notifications(tmp_path):
    class Notifier:
        value = {'enabled': False, 'asking': False, 'problem': None}

        def status(self):
            return self.value

        async def enable(self):
            self.value = {**self.value, 'enabled': True}
            return self.value

    async with opened_app(tmp_path, notifier=Notifier(), fragment='&view=approvals') as app:
        button = app.page.locator('#notify-button')
        await expect(button).to_have_text('Turn on Mac notifications')
        held, release, answered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold(route):
            if held.is_set():
                return await route.continue_()
            old = await route.fetch()
            held.set()
            await release.wait()
            await route.fulfill(response=old)
            answered.set()
        await app.page.route('**/api/status*', hold)
        await asyncio.wait_for(held.wait(), 8)
        await button.click()
        await expect(button).to_have_text('Turn off Mac notifications')
        await app.page.evaluate("""() => { window.labels = [];
          new MutationObserver(() => labels.push(document.querySelector('#notify-button').textContent))
            .observe(document.querySelector('#notify-button'), {childList: true}); }""")
        release.set()
        await asyncio.wait_for(answered.wait(), 8)
        await asyncio.sleep(0.5)
        assert await app.page.evaluate('labels') == []
        await app.page.unroute_all(behavior='wait')


GAPS = """() => [...document.querySelectorAll('.map-gate')].length - 1"""


async def test_the_map_shows_what_agents_may_do_and_opens_waiting_requests(tmp_path):
    async with opened_app(tmp_path) as app:
        page, card = app.page, app.page.locator('#approval-card')
        # local-agent may read everything without asking, but only the sample mail is connected:
        # one gap in the gate, and one line through it.
        await expect(page.locator('.map-agent')).to_have_text('local-agent')
        await expect(page.locator('.map-line')).to_have_count(3)
        await expect(page.locator('.map-agent')).to_have_attribute('aria-label', 'local-agent. May use without asking: Gmail. Asks first: Gmail.')
        assert await page.evaluate(GAPS) == 1
        first = asyncio.create_task(app.broker.approvals.submit('local-agent', 'gmail:send', 30))
        second = asyncio.create_task(app.broker.approvals.submit('local-agent', 'a-key', 30))
        labels = page.locator('.map-request')
        await expect(labels).to_have_count(2)
        await expect(labels.nth(1)).to_contain_text('a-key')
        await expect(page.locator('.map-service', has_text='API keys')).to_be_visible()
        # A label opens its request from any page, and answers nothing.
        await page.click('[data-view=activity]')
        await labels.nth(1).click()
        await expect(page.locator('#approvals-view')).to_be_visible()
        await expect(card).to_contain_text('a-key')
        await expect(labels.nth(1)).to_have_attribute('aria-pressed', 'true')
        assert not first.done() and not second.done()
        await card.get_by_role('button', name='Approve access').click()
        assert await asyncio.wait_for(second, 8) is True
        await expect(labels).to_have_count(1)
        # Asking every time closes the gate at once, even when the access cannot be loaded again.
        await page.click('[data-view=agents]')
        await page.route('**/api/access', lambda route: route.abort())
        await page.click('#mode-button')
        assert await asyncio.wait_for(first, 8) is False
        await expect(page.locator('.map-caption')).to_have_text('Asking you every time')
        await expect(page.locator('.map-gate')).to_have_count(1)


async def test_the_map_moves_when_an_agent_uses_its_access(tmp_path):
    async with opened_app(tmp_path) as app:
        line = app.page.locator('.map-line').nth(1)
        await expect(line).to_be_attached()
        await app.page.wait_for_function("() => performance.getEntriesByType('resource').some(e => e.name.endsWith('/api/access'))")
        before = await line.get_attribute('d')
        assert (await app.tools.execute('local-agent', 'gmail:read', 'search', query='x'))['ok']
        await expect(line).not_to_have_attribute('d', before, timeout=12000)
        await expect(line).to_have_attribute('d', before)


async def test_a_phone_shows_the_request_without_scrolling_sideways(tmp_path):
    async with opened_app(tmp_path, width=375) as app:
        app.broker.agent_registry.register('other-agent')
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'some-key', 30))
        await expect(app.page.locator('.map-request')).to_have_count(1)
        await expect(app.page.locator('.map-agent')).to_have_text('local-agent')  # only who is waiting
        assert await app.page.evaluate('document.documentElement.scrollWidth') == 375
        assert (await app.page.get_by_role('button', name='Approve access').bounding_box())['y'] < 900
        waiting.cancel()


async def test_every_waiting_request_can_be_chosen_on_the_map(tmp_path):
    async with opened_app(tmp_path) as app:
        for number in range(7):
            app.broker.agent_registry.register(f'agent-{number}')
        waiting = [asyncio.create_task(app.broker.approvals.submit(f'agent-{number}', f'key-{number}', 30)) for number in range(7)]
        await expect(app.page.locator('.map-request')).to_have_count(7)
        more = app.page.locator('.map-more')
        await expect(more).to_have_text('1 more agent')  # the one that is not waiting
        await expect(app.page.locator('.map-agent')).to_have_count(7)
        await more.press('Enter')
        await expect(app.page.locator('.map-agent')).to_have_count(8)
        await expect(app.page.locator('#map')).to_be_focused()
        # Read aloud, each button also says who asks.
        await app.page.locator('#map').get_by_role('button', name='agent-6: “key-6”').click()
        await expect(app.page.locator('#approval-card')).to_contain_text('key-6')
        for task in waiting:
            task.cancel()


async def test_without_the_access_the_map_shows_requests_but_no_access(tmp_path):
    async with opened_app(tmp_path) as app:
        page, agent = app.page, app.page.locator('.map-agent')
        await expect(page.locator('.map-gate')).to_have_count(2)
        await page.route('**/api/access', lambda route: route.abort())
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', name, 30)) for name in ('first-key', 'gmail:send')]
        await expect(page.locator('.map-gate')).to_have_count(1, timeout=12000)
        await expect(agent).to_have_text('local-agent')
        assert await agent.get_attribute('aria-label') is None
        await page.reload()
        await expect(page.locator('.map-request')).to_have_count(2)
        await page.locator('.map-request', has_text='Send an email').click()
        await expect(page.locator('#approval-card')).to_contain_text('gmail:send')
        for task in waiting:
            task.cancel()


@pytest.mark.parametrize('asked_again', [False, True])
async def test_the_map_has_changed_before_the_page_says_that_access_is_gone(tmp_path, asked_again):
    async with opened_app(tmp_path) as app:
        page = app.page
        await expect(page.locator('.map-agent')).to_have_count(1)
        await page.click('nav[aria-label=Main] [data-view=agents]')
        asked = 0

        async def answer(route):
            nonlocal asked
            asked += 1
            if asked_again and asked == 1:  # another question replaces this one, and only this one is answered
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                await route.continue_()

        async def revoke(route):
            await page.route('**/api/access', answer)
            await route.continue_()
        await page.route('**/api/agent-revoke', revoke)
        await page.get_by_role('button', name='Remove access').click()
        await page.evaluate('''() => new MutationObserver(() => {
          if (document.getElementById('notice').textContent.includes('no longer has access')) window.left ??= document.querySelectorAll('.map-agent').length;
        }).observe(document.getElementById('notice'), {childList: true, characterData: true, subtree: true})''')
        await page.click('#confirm-revoke')
        await expect(page.locator('#notice')).to_contain_text('no longer has access')
        assert await page.evaluate('window.left') == 0
        await page.unroute_all(behavior='ignoreErrors')


async def test_a_change_whose_answer_was_lost_still_renews_the_map(tmp_path):
    async with opened_app(tmp_path) as app:
        page = app.page
        await expect(page.locator('.map-agent')).to_have_count(1)
        await page.click('nav[aria-label=Main] [data-view=agents]')

        async def lost(route):
            await route.fetch()
            await route.abort()
        await page.route('**/api/agent-revoke', lost)
        await page.get_by_role('button', name='Remove access').click()
        await page.click('#confirm-revoke')
        await expect(page.locator('.map-agent')).to_have_count(0, timeout=2500)  # the next look by itself comes later


async def test_what_went_wrong_is_said_without_waiting_for_the_map(tmp_path):
    async with opened_app(tmp_path) as app:
        page = app.page
        await expect(page.locator('#mode-button')).to_be_enabled()
        await page.route('**/api/access', lambda route: asyncio.sleep(0))  # no answer
        await page.route('**/api/mode', lambda route: route.fulfill(status=409, json={'ok': False, 'reason': 'Not now.'}))
        took = await page.evaluate('''() => new Promise(done => {
          const began = performance.now(), look = () => document.getElementById('notice').textContent.includes('Not now.') ? done(performance.now() - began) : requestAnimationFrame(look);
          document.getElementById('mode-button').click(); look(); })''')
        assert took < 900
        await page.unroute_all(behavior='ignoreErrors')


async def test_the_project_list_folds_away_also_when_a_refresh_showed_the_first_one(tmp_path):
    async with opened_app(tmp_path) as app:
        jobs, page = Jobs(app.broker.agent_registry), app.page
        app.broker.jobs = jobs
        await page.click('.nav-item[data-view=jobs]')
        projects, added = page.locator('.job-projects'), asyncio.Event()

        async def slow(route):
            answer = await route.fetch()
            await added.wait()
            await route.fulfill(response=answer)
        await page.route('**/api/job-project-add', slow)
        await projects.get_by_label('Add a project').fill('owner/Room-Finder')
        async with page.expect_request('**/api/job-project-add'):
            await projects.get_by_role('button', name='Add').click()
        for _ in range(100):
            if jobs.projects:
                break
            await asyncio.sleep(0.05)
        await page.click('#jobs-view >> text=Refresh')
        await expect(projects.locator('.job-project')).to_have_count(1)
        added.set()
        await expect(page.locator('#notice')).to_have_text('Added.')
        await expect(projects).not_to_have_attribute('open', '')


@pytest.mark.parametrize('start, begun', [({'dateTime': '2020-01-01T10:00:00Z'}, True), ({'date': '2020-01-01'}, True), ({'dateTime': '2099-01-01T10:00:00Z'}, False), ({'date': '2099-01-01'}, False)])
async def test_a_request_says_when_its_event_has_already_begun(tmp_path, start, begun):
    async with opened_app(tmp_path) as app:
        card, common = app.page.locator('#approval-card'), {'account': 'me@example.test', 'calendar_id': 'primary'}
        for extra in {'event': {'summary': 'Lunch', 'start': start, 'end': start}}, {'event_id': 'event12345', 'cancel_event': {'summary': 'Dinner', 'start': start, 'end': start}}:
            asked = asyncio.create_task(app.broker.approvals.submit('local-agent', 'calendar:write', 60, json.dumps({**common, **extra}), True))
            await expect(card.locator('h2')).to_contain_text('Lunch' if 'event' in extra else 'Dinner')
            await expect(card.get_by_text('It has already begun')).to_be_visible(visible=begun)
            await card.get_by_role('button', name='Reject').click()
            assert await asked is False


async def test_an_open_request_says_so_once_its_event_begins(tmp_path):
    async with opened_app(tmp_path) as app:
        card, soon = app.page.locator('#approval-card'), (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=6)).isoformat()
        asked = asyncio.create_task(app.broker.approvals.submit('local-agent', 'calendar:write', 60, json.dumps(
            {'account': 'me@example.test', 'calendar_id': 'primary', 'event': {'summary': 'Lunch', 'start': {'dateTime': soon}, 'end': {'dateTime': soon}}}), True))
        await expect(card.locator('h2')).to_contain_text('Lunch')
        await expect(card.get_by_text('It has already begun')).to_be_hidden()
        await card.locator('h2').evaluate('heading => { heading.dataset.same = "yes"; }')
        await expect(card.get_by_text('It has already begun')).to_be_visible(timeout=12000)
        await expect(card.locator('h2')).to_have_attribute('data-same', 'yes')  # not drawn again
        await card.get_by_role('button', name='Reject').click()
        assert await asked is False


async def test_a_request_about_an_event_without_a_start_can_be_answered(tmp_path):
    async with opened_app(tmp_path) as app:
        card = app.page.locator('#approval-card')
        asked = asyncio.create_task(app.broker.approvals.submit('local-agent', 'calendar:write', 60, json.dumps(
            {'account': 'me@example.test', 'calendar_id': 'primary', 'event_id': 'event12345', 'cancel_event': {'summary': 'Dinner'}}), True))
        await expect(card.locator('h2')).to_contain_text('Dinner')
        await expect(card.get_by_text('It has already begun')).to_be_hidden()
        await card.get_by_role('button', name='Approve cancelling').click()
        assert await asked is True


async def test_a_whole_day_begins_in_the_time_zone_of_the_event(tmp_path):
    async with opened_app(tmp_path) as app:
        card = app.page.locator('#approval-card')
        # Kiritimati is a day ahead of Pago Pago, always.
        for zone, begun in ('Pacific/Kiritimati', True), ('Pacific/Pago_Pago', False):
            day = datetime.datetime.now(ZoneInfo('Pacific/Kiritimati')).date().isoformat()
            start = {'date': day, 'timeZone': zone}
            asked = asyncio.create_task(app.broker.approvals.submit('local-agent', 'calendar:write', 60, json.dumps(
                {'account': 'me@example.test', 'calendar_id': 'primary', 'event': {'summary': zone, 'start': start, 'end': start}}), True))
            await expect(card.locator('h2')).to_contain_text(zone)
            await expect(card.get_by_text('It has already begun')).to_be_visible(visible=begun)
            await card.get_by_role('button', name='Reject').click()
            assert await asked is False


async def test_another_change_does_not_keep_old_access_longer(tmp_path):
    async with opened_app(tmp_path) as app:
        page = app.page
        await expect(page.locator('.map-agent')).to_have_count(1)
        await page.click('nav[aria-label=Main] [data-view=agents]')
        await page.get_by_role('button', name='Remove access').click()
        await page.route('**/api/access', lambda route: asyncio.sleep(0))  # no answer
        # Another change shortly before the second in which an answer has to come is over.
        await page.evaluate('''() => {
          const began = performance.now(); document.getElementById('confirm-revoke').click();
          setTimeout(() => document.getElementById('mode-button').click(), 750);
          const look = () => { if (document.querySelector('.map-agent')) return requestAnimationFrame(look); window.gone = performance.now() - began; };
          look(); }''')
        await page.wait_for_function('() => window.gone', polling=100)
        assert await page.evaluate('window.gone') < 1500
        await page.unroute_all(behavior='ignoreErrors')


async def test_access_is_never_shown_from_before_mail_or_a_sleep(tmp_path):
    async with opened_app(tmp_path) as app:
        page, agent = app.page, app.page.locator('.map-agent', has_text='local-agent')
        await expect(agent).to_be_visible()
        # In Mail, where the map is hidden, access is still asked for.
        await page.click('nav[aria-label=Main] [data-view=inbox]')
        app.broker.agent_registry.revoke('local-agent')
        for _ in range(2):  # the first answer can be to a question from before the change
            async with page.expect_response(lambda response: response.url.endswith('/api/access')) as asked:
                pass
            await (await asked.value).finished()
        await page.wait_for_timeout(100)
        held = asyncio.Event()

        async def hold(route):
            await held.wait()
            await route.continue_()
        await page.route('**/api/access', hold)
        await page.click('[data-view=approvals]')
        await expect(agent).to_have_count(0)
        held.set()
        await page.unroute_all(behavior='wait')
    (tmp_path / 'second').mkdir()
    async with opened_app(tmp_path / 'second') as app:
        page, gate = app.page, app.page.locator('.map-agent')
        await expect(gate).to_have_count(1)
        await page.route('**/api/access', lambda route: asyncio.sleep(0))  # no answer
        await page.evaluate('''() => { const now = Date.now; Date.now = () => now() + 3600000; document.dispatchEvent(new Event('visibilitychange')); }''')
        assert await gate.count() == 0
        await page.unroute_all(behavior='ignoreErrors')


async def test_a_revoked_agent_leaves_the_map(tmp_path):
    async with opened_app(tmp_path) as app:
        await expect(app.page.locator('.map-agent')).to_have_count(1)
        await app.page.click('[data-view=agents]')
        await app.page.get_by_role('button', name='Remove access').click()
        await app.page.click('#confirm-revoke')
        await expect(app.page.locator('.map-agent')).to_have_count(0, timeout=3000)
        await expect(app.page.locator('.map-empty')).to_contain_text('No agents yet')


async def test_out_of_reach_the_map_shows_no_access(tmp_path):
    async with opened_app(tmp_path) as app:
        gate = app.page.locator('.map-gate')
        await expect(gate).to_have_count(2)
        await app.page.route('**/api/*', lambda route: route.abort())
        await expect(gate).to_have_count(1)
        await expect(app.page.locator('#connection-label')).to_contain_text('Not connected')
        # Opening another page does not bring it back while the status check still fails.
        await app.page.unroute_all(behavior='wait')
        await app.page.route('**/api/status*', lambda route: route.abort())
        await expect(app.page.locator('#connection-label')).to_contain_text('Not connected')
        await app.page.click('[data-view=activity]')
        await app.page.wait_for_timeout(2500)
        await expect(gate).to_have_count(1)
        await app.page.unroute_all(behavior='wait')
        await expect(gate).to_have_count(2)


async def test_the_map_waits_for_the_first_status_check(tmp_path):
    async with opened_app(tmp_path) as app:
        release = asyncio.Event()

        async def hold(route):
            await release.wait()
            await route.continue_()
        await app.page.route('**/api/status*', hold)
        await app.page.reload()
        await app.page.wait_for_timeout(1500)
        await expect(app.page.locator('#connection-label')).to_have_text('Connecting…')
        await expect(app.page.locator('.map-line')).to_have_count(0)
        release.set()
        await expect(app.page.locator('.map-gate')).to_have_count(2)


async def test_an_agent_cannot_break_the_map_with_the_name_of_a_key(tmp_path):
    async with opened_app(tmp_path) as app:
        names = ['constructor', '__proto__:x', 'toString', 'gmail:custom', 'github']
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', name, 30)) for name in names]
        labels = app.page.locator('.map-request')
        await expect(labels).to_have_count(5)
        await expect(app.page.locator('.map-service', has_text='API keys')).to_have_count(1)
        # Every line ends beside "API keys", also for the keys named like a service.
        assert await app.page.locator('.map-ahead').evaluate_all('''paths => {
            const keys = [...document.querySelectorAll('.map-service')].find(item => item.textContent === 'API keys');
            return paths.filter(path => Math.abs(path.getPointAtLength(path.getTotalLength()).y - parseFloat(keys.style.top)) < 30).length === 5;
        }''')
        for number, name in enumerate(names):
            await expect(labels.nth(number)).to_contain_text(name)
        await labels.nth(2).click()
        await expect(app.page.locator('#approval-card')).to_contain_text('toString')
        for task in waiting:
            task.cancel()


async def test_a_stalled_refresh_clears_old_access_while_an_unknown_agent_waits(tmp_path):
    async with opened_app(tmp_path) as app:
        gate = app.page.locator('.map-gate')
        await expect(gate).to_have_count(2)
        await app.page.route('**/api/access', lambda route: None)  # never answered
        waiting = asyncio.create_task(app.broker.approvals.submit('new-agent', 'some-key', 60))
        await expect(app.page.locator('.map-request')).to_have_count(1)
        # Opening other pages asks again each time, which must not put off the end of the wait.
        for view in ('activity', 'approvals') * 2:
            await app.page.click(f'[data-view={view}]')
            await app.page.wait_for_timeout(3500)
        await expect(app.page.locator('.map-agent', has_text='local-agent')).to_have_count(0, timeout=2000)
        waiting.cancel()


async def test_old_access_goes_in_time_when_the_status_check_stalls_too(tmp_path):
    async with opened_app(tmp_path) as app:
        gate = app.page.locator('.map-gate')
        await expect(gate).to_have_count(2)
        await app.page.route('**/api/access', lambda route: None)  # never answered
        await app.page.click('[data-view=activity]')
        await app.page.wait_for_timeout(5000)
        await app.page.route('**/api/status*', lambda route: None)
        await app.page.click('[data-view=approvals]')
        await expect(gate).to_have_count(1, timeout=6500)  # before either of these two gives up by itself


async def test_the_focus_stays_on_the_map_when_an_agent_stops_being_a_button(tmp_path):
    async with opened_app(tmp_path) as app:
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'some-key', 60))
        await expect(app.page.locator('.map-request')).to_have_count(1)
        await app.page.locator('button.map-agent').focus()
        await app.page.route('**/api/access', lambda route: route.abort())
        await expect(app.page.locator('button.map-agent')).to_have_count(0, timeout=12000)
        await expect(app.page.locator('#map')).to_be_focused()
        waiting.cancel()


async def test_access_that_goes_away_does_not_wait_for_a_movement(tmp_path):
    async with opened_app(tmp_path) as app:
        assert await app.page.evaluate("""async () => {
            const {createMap} = await import('/app/map.js');
            const target = document.createElement('div'); target.style.width = '900px'; document.body.append(target);
            const map = createMap(target, {}), agents = [{id: 'worker', name: 'worker', access: {'gmail:read': 'allow'}}];
            const gates = () => target.querySelectorAll('.map-gate').length, counts = [];
            map.update({agents, services: [{id: 'gmail', label: 'Gmail', connected: true}], known: true, mode: 'auto', waiting: []});
            const line = target.querySelector('.map-line'), rest = line.getAttribute('d');
            map.used('worker', 'gmail:send');  // approved, so not through the gap for reading
            await new Promise(done => setTimeout(done, 200));
            if (line.getAttribute('d') !== rest) return 'moved for an approved send';
            counts.push(gates()); map.used('worker', 'gmail:read');
            await new Promise(done => setTimeout(done, 200));
            map.update({agents: [], services: [], known: false}); counts.push(gates());
            await new Promise(done => setTimeout(done, 300)); counts.push(gates());
            return counts;
        }""") == [2, 1, 1]


async def test_choosing_a_request_on_a_phone_brings_it_into_view(tmp_path):
    async with opened_app(tmp_path, width=375) as app:
        page = app.page
        waiting = [asyncio.create_task(app.broker.approvals.submit(f'agent-{number}', f'key-{number}', 60)) for number in range(20)]
        await expect(page.locator('.map-request')).to_have_count(20)
        heading = page.locator('#approval-card h2')
        assert (await heading.bounding_box())['y'] > 900
        await page.locator('.map-request', has_text='key-1').first.click()
        await expect(heading).to_be_focused()
        await expect(heading).to_be_in_viewport()
        await expect(page.locator('#approval-card')).to_contain_text('key-1')
        # A second tap where the page just moved must not answer it.
        assert await page.locator('#approval-card .actions button').evaluate_all('buttons => buttons.every(b => b.disabled)')
        await expect(page.get_by_role('button', name='Approve access')).to_be_enabled()
        for task in waiting:
            task.cancel()


async def test_waiting_requests_can_be_reviewed_with_the_keyboard_and_without_the_map(tmp_path):
    async with opened_app(tmp_path) as app:
        page, card = app.page, app.page.locator('#approval-card')
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', name, 60)) for name in ('first-key', 'second-key')]
        await page.locator('.map-request', has_text='second-key').press('Enter')
        await expect(card).to_contain_text('second-key')
        await expect(card.locator('h2')).to_be_focused()
        await expect(page.locator('#queue-count')).to_have_text('2 requests are waiting.')
        tabs = page.locator('#queue button')
        await expect(tabs.nth(1)).to_have_attribute('aria-pressed', 'true')
        await page.get_by_role('group', name='Waiting requests', exact=True).get_by_role('button', name='local-agent: “first-key”').press('Enter')
        await expect(card).to_contain_text('first-key')
        await expect(card.locator('h2')).to_be_focused()
        assert await card.locator('h2').evaluate('heading => getComputedStyle(heading).outlineStyle') == 'solid'
        # A marble that had the focus leaves with its request. The focus goes to the heading, not to another button.
        await tabs.nth(1).focus()
        waiting[1].cancel()
        await expect(tabs).to_have_count(1)
        await expect(card.locator('h2')).to_be_focused()
        waiting.append(asyncio.create_task(app.broker.approvals.submit('local-agent', 'second-key', 60)))
        await expect(tabs).to_have_count(2)
        await page.get_by_role('button', name='Reject').click()
        await expect(tabs).to_have_count(1)
        await expect(page.get_by_role('status').filter(has_text='1 request is waiting.')).to_have_count(1)
        await expect(card).to_contain_text('second-key')
        for task in waiting:
            task.cancel()


async def test_a_waiting_key_does_not_hide_what_else_the_agent_asks_for(tmp_path):
    async with opened_app(tmp_path) as app:
        app.broker.set_mode('manual')
        service = app.page.locator('.map-ahead')
        await expect(service).to_have_count(1)  # Gmail
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'some-key', 60))
        await expect(app.page.locator('.map-request')).to_have_count(1)
        await expect(service).to_have_count(2)  # the key and Gmail
        waiting.cancel()


@pytest.mark.parametrize('status, error', [('unavailable', 'GitHub account status could not be checked.'),
                                           ('needs_reconnect', 'GitHub authorization needs renewal.')])
async def test_a_service_that_could_not_be_checked_is_not_called_connected(tmp_path, status, error):
    async with opened_app(tmp_path) as app:
        await app.page.route('**/api/connections', lambda route: route.fulfill(json={'ok': True, 'data': {'services': [
            {'service': 'github', 'status': status, 'account': {'login': 'octocat'},
             'agents': [{'name': 'reader', 'permissions': {'github:read': 'allow'}, 'temporary_grants': []}], 'reconnecting': False,
             'error': error}]}}))
        await app.page.click('[data-view=agents]')
        await app.page.click('[data-view=connections]')
        card = app.page.locator('.connection-card')
        await expect(card).to_contain_text(error + ' The saved account is octocat.')
        await expect(card).not_to_contain_text('Connected as')
        await expect(card).to_contain_text('Once it works again, these agents may use it or ask to: reader.')


async def test_changing_a_connected_account_needs_a_tick_and_connecting_the_first_does_not(tmp_path):
    async with opened_app(tmp_path) as app:
        service = {'agents': [{'name': 'reader', 'permissions': {'gmail:read': 'allow'}, 'temporary_grants': []},
                              {'name': 'sender', 'permissions': {'gmail:draft': 'deny', 'gmail:send': 'ask'}, 'temporary_grants': []},
                              {'name': 'nobody', 'permissions': {'gmail:read': 'deny'}, 'temporary_grants': []}], 'reconnecting': False}
        await app.page.route('**/api/connections', lambda route: route.fulfill(json={'ok': True, 'data': {'services': [
            {**service, 'service': 'gmail', 'status': 'connected', 'account': {'email': 'me@example.test'}},
            {**service, 'service': 'calendar', 'status': 'disconnected', 'account': None}]}}))
        await app.page.click('[data-view=agents]')
        await app.page.click('[data-view=connections]')
        gmail, calendar = app.page.locator('.connection-card').first, app.page.locator('.connection-card').last
        await expect(gmail).to_contain_text('Connected as me@example.test')
        await expect(gmail).to_contain_text('Agents that may use it or ask to: reader.')
        await gmail.get_by_text('Sign in again or change the account').click()
        connect = gmail.get_by_role('button', name='Connect Gmail', exact=True)
        await expect(connect).to_be_disabled()
        await gmail.get_by_role('checkbox').check()
        await expect(connect).to_be_enabled()
        async with app.page.expect_request('**/api/gmail-reconnect') as sent:
            await app.page.route('**/api/gmail-reconnect', lambda route: route.fulfill(status=400, json={'ok': False, 'reason': 'Stopped here'}))
            await connect.click()
        assert (await sent.value).post_data_json == {'service': 'gmail', 'replace': True}
        await expect(calendar.get_by_role('button', name='Connect Google Calendar')).to_be_enabled()
        await expect(calendar.get_by_role('button', name='Disconnect')).to_have_count(0)


async def test_checking_the_log_says_what_was_changed(tmp_path):
    async with opened_app(tmp_path) as app:
        for name in ('gmail:read', 'gmail:send', 'gmail:draft'):
            app.tools.audit('local-agent', name, 'rule', 'auto', 'denied')
        await app.page.click('[data-view=activity]')
        check, result = app.page.get_by_role('button', name='Check the whole log for changes'), app.page.locator('#activity-result')
        await check.click()
        await expect(result).to_contain_text('Nothing was changed or removed. Checked 3 records since')
        await expect(check).to_be_enabled()
        log = Path(app.broker.config.logs_path)
        log.write_text(log.read_text().replace('gmail:send', 'gmail:read'))
        await check.click()
        await expect(result).to_contain_text('Found 1 problem.')
        await expect(result.locator('li')).to_have_text('audit.log, line 2: this record was changed.')


async def test_activity_is_in_plain_words_that_an_agent_cannot_borrow(tmp_path):
    async with opened_app(tmp_path) as app:
        audit = app.tools.audit
        audit('local-agent', 'gmail:send', 'rule', 'auto', 'escalated')
        audit('operator', 'agent:revoke', 'old-agent', 'auto', 'completed')
        audit('local-agent', 'agent:revoke', 'rule', 'auto', 'denied')  # a key an agent asked for by this name
        await app.page.click('[data-view=activity]')
        rows = app.page.locator('#activity-list .activity-row')
        await expect(rows).to_have_count(3)
        await expect(app.page.locator('.day')).to_have_text('Today')
        await expect(rows.nth(0)).to_contain_text('agent:revoke')
        await expect(rows.nth(0)).to_contain_text('Refused')
        await expect(rows.nth(1)).to_contain_text('Removed an agent')
        await expect(rows.nth(2)).to_contain_text('Gmail: Send email')
        await expect(rows.nth(2)).to_contain_text('Asked you')


async def test_activity_says_what_to_check_when_a_change_was_not_confirmed(tmp_path):
    async with opened_app(tmp_path, width=390) as app:
        app.broker.audit.log(agent='local-agent', credential_requested='calendar.school:write', policy_matched='answer_event', decision='uncertain', mode='auto', token_expiry=None)
        await app.page.click('[data-view=activity]')
        row = app.page.locator('#activity-list .activity-row').first
        await expect(row).to_contain_text('Not certain')
        await expect(row).to_contain_text('It may have worked. Look in Google Calendar (school) before trying again.')
        assert await app.page.evaluate('document.documentElement.scrollWidth <= innerWidth')


async def test_activity_from_another_year_is_not_called_today(tmp_path):
    async with opened_app(tmp_path) as app:
        now = datetime.datetime.now().astimezone()
        old = now - datetime.timedelta(days=4 * 365 + 1)  # the same day of the month, four years ago
        rows = [{'timestamp': at.isoformat(), 'agent': 'local-agent', 'credential_requested': 'gmail:read', 'decision': 'approved',
                 'policy_matched': 'rule'} for at in (now, old)]
        await app.page.route('**/api/activity', lambda route: route.fulfill(json={'ok': True, 'data': {'activity': rows}}))
        await app.page.click('[data-view=activity]')
        days = app.page.locator('.day')
        await expect(days.first).to_have_text('Today')
        await expect(app.page.get_by_role('heading', name='Today')).to_have_count(1)
        await expect(days.last).to_contain_text(str(old.year))


async def test_the_inbox_names_senders_and_the_open_email_shows_the_address(tmp_path):
    async with opened_app(tmp_path) as app:
        email = {'id': 'm1', 'subject': 'Lunch', 'snippet': 'Hi', 'date': 'Tue, 29 Dec 2026 10:00:00 +0000', 'to': ['me@example.test'],
                 'parts': [{'type': 'text/plain', 'content': 'Hi'}]}
        senders = ['"Bank of Money" <thief@evil.test>', 'plain@example.test']
        await app.page.route('**/api/inbox*', lambda route: route.fulfill(json={'ok': True, 'data': {
            'messages': [{**email, 'from': [sender]} for sender in senders], 'next_page_token': None}}))
        await app.page.route('**/api/read*', lambda route: route.fulfill(json={'ok': True, 'data': {**email, 'from': senders[:1]}}))
        await app.page.click('[data-view=inbox]')
        await expect(app.page.locator('.mail-row')).to_have_count(2)
        assert await app.page.locator('.sender span').all_text_contents() == ['Bank of Money', 'plain@example.test']
        await app.page.locator('.mail-row').first.click()
        await expect(app.page.locator('#message-detail')).to_contain_text('thief@evil.test')
        await expect(app.page.locator('#message-detail')).to_contain_text('2026')


async def test_an_account_is_added_given_permissions_and_removed(tmp_path):
    async with opened_app(tmp_path) as app:
        page, view = app.page, app.page.locator('#connections-view')
        policies = app.broker.config.policies_path
        page.on('dialog', lambda dialog: asyncio.ensure_future(dialog.accept()))
        await page.click('[data-view=agents]')
        await page.click('[data-view=permissions]')
        # With one account there is nothing to choose.
        await expect(page.locator('#permissions-view .choices')).to_contain_text('Send email')
        await expect(page.locator('#permissions-view [name=account]')).to_be_hidden()
        await page.click('[data-view=connections]')
        await view.get_by_text('Add another account').click()
        await view.locator('[name=name]').fill('My mail')
        await view.get_by_role('button', name='Add account').click()
        await expect(view.locator('.connection-message')).to_contain_text('lowercase letters, numbers or hyphens')
        await view.locator('[name=name]').fill('Work')
        await view.get_by_role('button', name='Add account').click()
        card = view.locator('[data-account="gmail.work"]')
        await expect(card.locator('h3')).to_be_focused()
        await expect(card).to_contain_text('Not connected')
        await expect(view.locator('.connection-card')).to_have_count(4)
        # Its sign-in names the account, so it cannot replace the main one.
        await page.route('**/api/gmail-reconnect', lambda route: route.fulfill(status=400, json={'ok': False, 'reason': 'Stopped here'}))
        async with page.expect_request('**/api/gmail-reconnect') as sent:
            await card.get_by_role('button', name='Connect Gmail (work)').click()
        assert (await sent.value).post_data_json == {'service': 'gmail', 'replace': False, 'account': 'work', 'account_id': app.broker.accounts.identity('gmail', 'work')}

        await page.click('[data-view=permissions]')
        form = page.locator('#permissions-view')
        await form.locator('[name=account]').select_option('work')
        read = form.locator('input[name="gmail.work:read"]')
        await expect(read).to_have_count(3)
        await expect(form.locator('input[name="gmail.work:send"]')).to_have_count(2)
        await read.nth(2).check()
        await form.get_by_role('button', name='Review changes').click()
        await expect(form.locator('dialog')).to_contain_text('local-agent and Gmail (work), at all times')
        await form.get_by_role('button', name='Save permissions').click()
        await expect(page.locator('#notice')).to_contain_text('Permissions saved')
        assert app.broker.engine.evaluate('local-agent', 'gmail.work:read').auto_approve is True
        await expect(form.locator('[name=account]')).to_have_value('work')
        # A service without another account has no choice, and keeps none from before.
        await form.get_by_role('radio', name='GitHub').check()
        await expect(form.locator('[name=account]')).to_be_hidden()
        await expect(form.locator('input[name="github:read"]')).to_have_count(3)

        await page.click('[data-view=grants]')
        grants = page.locator('#grants-view')
        await grants.locator('[name=resource]').select_option('gmail.work:send')
        # The closed list names the account too.
        assert await grants.locator('[name=resource] option:checked').text_content() == 'Send email (work)'
        await expect(grants.locator('[name=permission] option')).to_have_text(['Ask me each time'])
        await grants.get_by_role('button', name='Review').click()
        await grants.get_by_role('button', name='Give access').click()
        await expect(grants).to_contain_text('local-agent · Gmail (work): Send email')

        await page.click('[data-view=connections]')
        await card.get_by_role('button', name='Remove Gmail (work)').press('Enter')
        await expect(card).to_have_count(0)
        await expect(view.locator('.connection-message')).to_have_text('Gmail (work) removed.')
        await expect(view.locator('h2').first).to_be_focused()
        assert not app.broker.accounts.exists('gmail', 'work') and 'gmail.work' not in open(policies).read()
        await page.click('[data-view=activity]')
        await expect(page.locator('#activity-list .activity-row').first).to_contain_text('Gmail (work) connection')


async def add_account(app, service, name):
    """Through the app's own address, as the button does, so that the page knows it too."""
    assert await app.page.evaluate("""async account => (await (await fetch('/api/account-add', {method: 'POST', body: JSON.stringify(account),
        headers: {Authorization: 'Bearer ' + sessionStorage.getItem('agentgate-operator'), 'Content-Type': 'application/json'}})).json()).ok""",
                                   {'service': service, 'name': name})


@pytest.mark.parametrize('width', [1280, 390])
async def test_a_request_for_an_added_account_is_reviewed_like_any_other_and_names_it(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        page, card = app.page, app.page.locator('#approval-card')
        await add_account(app, 'gmail', 'work')
        work, mailbox = app.broker.accounts.tools('gmail', 'work'), FakeService()
        work.provider._factory = lambda: mailbox
        app.broker.store.update({work.provider.token_name: '{}', work.provider.account_name: json.dumps({'email': 'me@work.test'})})
        asked = asyncio.create_task(work.send_draft('local-agent', 'draft-1'))
        await expect(card.locator('h2')).to_have_text('Test subject')
        for text in ('Gmail (work): Send email', 'me@work.test', 'gmail.work:send', 'Hello!'):
            await expect(card).to_contain_text(text)
        await expect(page.locator('.map-request')).to_contain_text('Send an email (work)')
        end = page.locator('.map-service', has=page.locator('.map-account'))
        await expect(end).to_have_text('Gmail work')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        # A key may have any name, but not one that reads the same.
        for name in ('Send an email (work)', 'Gmail (work): Send email'):
            mimic = asyncio.create_task(app.broker.approvals.submit('local-agent', name, 30))
            label = page.locator('.map-request', has_text=f'“{name}”')
            await label.click()
            await expect(card.locator('.detail-value').first).to_have_text(f'“{name}”')
            await card.get_by_role('button', name='Reject').click()
            assert await asyncio.wait_for(mimic, 8) is False
            await expect(label).to_have_count(0)
        await card.get_by_role('button', name='Approve send').click()
        assert (await asyncio.wait_for(asked, 8))['ok'] and len(sends(mailbox)) == 1 and not sends(app.gmail)

        for service, preview, button in (
                ('github', {'comment': {'account': 'octo-work', 'owner': 'o', 'repo': 'r', 'number': 1, 'url': 'https://github.com/o/r/issues/1', 'body': 'Hi'}}, 'Approve comment'),
                ('calendar', {'account': 'me@work.test', 'calendar_id': 'primary', 'event_id': 'e1', 'cancel_event': {'summary': 'Lunch', 'start': {'date': '2026-11-21'}, 'end': {'date': '2026-11-22'}}}, 'Approve cancelling')):
            asked = asyncio.create_task(app.broker.approvals.submit('local-agent', f'{service}.work:write', 30, json.dumps(preview), True))
            await card.get_by_role('button', name=button).click()
            assert await asyncio.wait_for(asked, 8) is True


async def test_the_map_and_the_agents_page_show_what_may_be_done_with_an_added_account(tmp_path):
    async with opened_app(tmp_path) as app:
        await add_account(app, 'gmail', 'work')
        app.broker.store.store(app.broker.accounts.tools('gmail', 'work').provider.token_name, '{}')
        await add_account(app, 'github', 'a-very-long-name-for-an-accoun')
        app.broker.engine = PolicyEngine([{'name': 'w', 'agent': 'local-agent', 'credential': 'gmail.work:read', 'auto_approve': True}])
        await app.page.click('[data-view=agents]')
        await expect(app.page.locator('.agent-card')).to_contain_text('Read Gmail (work)')
        await expect(app.page.locator('.map-agent')).to_have_attribute('aria-label', 'local-agent. May use without asking: Gmail (work). Asks first: Gmail, Gmail (work).')
        await expect(app.page.locator('.map-service', has_text='a-very-long')).to_contain_text('Not connected')
        assert await app.page.evaluate(GAPS) == 1
        await expect(app.page.locator('.map-service')).to_have_count(5)


async def test_a_sign_in_that_runs_keeps_asking_about_its_own_account(tmp_path):
    async with opened_app(tmp_path) as app:
        page, accounts = app.page, app.broker.accounts
        await add_account(app, 'gmail', 'work')
        old, asked = accounts.identity('gmail', 'work'), []
        await page.route('**/api/gmail-reconnect', lambda route: route.fulfill(json={'ok': True, 'data': {}}))
        async def status(route):
            asked.append(route.request.url)
            await route.fulfill(json={'ok': True, 'data': {'active': True, 'state': 'connecting'}})
        await page.route('**/api/reconnect-status*', status)
        await page.click('[data-view=agents]')
        await page.click('[data-view=connections]')
        await page.get_by_role('button', name='Connect Gmail (work)').click()
        await expect(page.locator('.connection-message')).to_contain_text('Finish signing in')
        # Another tab replaces the account, and this one is refreshed.
        accounts.remove('gmail', 'work')
        accounts.add('gmail', 'work')
        new = accounts.identity('gmail', 'work')
        await page.route('**/api/connections', lambda route: route.fulfill(json={'ok': True, 'data': {'services': [
            {'service': 'gmail', 'name': 'work', 'id': new, 'status': 'disconnected', 'account': None, 'agents': [], 'reconnecting': False}]}}))
        async with page.expect_response('**/api/connections'):
            await page.locator('#connections-view').get_by_role('button', name='Refresh').click()
        await expect(page.locator('.connection-card')).to_have_count(1)
        before = len(asked)
        async with asyncio.timeout(8):
            while len(asked) < before + 2:
                await asyncio.sleep(0.05)
        assert all(old in url and new not in url for url in asked)


@pytest.mark.parametrize('status,words', [(400, 'A recipient is required.'), (500, 'Operation failed. Check Gmail before saving again; the draft may have been created.')])
async def test_a_draft_that_was_not_saved_says_to_check_only_when_it_may_exist(tmp_path, status, words):
    async with opened_app(tmp_path) as app:
        reason = words.split(' Check Gmail')[0]
        await app.page.route('**/api/draft', lambda route: route.fulfill(status=status, json={'ok': False, 'reason': reason}))
        await app.page.click('[data-view=inbox]')
        await app.page.click('#compose-button')
        for name in ('to', 'subject', 'body'):
            await app.page.fill(f'#compose-form [name={name}]', 'x')
        await app.page.click('#compose-form [type=submit]')
        await expect(app.page.locator('#notice')).to_have_text(words)


@pytest.mark.parametrize('width', [1280, 390])
async def test_a_jobs_question_is_answered_and_its_claims_stand_apart_from_what_was_found(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        jobs = app.broker.jobs = Jobs(app.broker.agent_registry)
        job_id = jobs.start('local-agent', 'Fix <b>it</b>\u202e', 'No merging')['job_id']
        jobs.ask('local-agent', job_id, 'Blue or red?', 'Blue')
        link = 'https://github.com/owner/repo/pull/7'
        jobs.finish('local-agent', job_id, 'done', [{'text': 'All checks passed', 'pull_request': link}, {'text': 'Told nobody'}], 'Phones')
        jobs.save_checks(job_id, [{'verdict': 'problem', 'text': 'repo #7 was not found.'}, None], pending=False, settled=True)
        page = app.page
        await expect(page.locator('#jobs-badge')).to_have_text('1')
        await expect(page.locator('.map-caption')).to_have_text('1 question for you')
        await page.click('.nav-item[data-view=jobs]')
        job = page.locator('.job')
        await expect(page.locator('.job-questions .said .question')).to_have_text('Blue or red?')
        await expect(job.locator('h3')).to_have_text('“Fix <b>it</b>[U+202E]”')
        await expect(job).to_contain_text('local-agent says it is done')
        await expect(job.locator('.found').nth(0)).to_have_text('Look at this repo #7 was not found.')
        await expect(job.locator('.found').nth(1)).to_contain_text('Its word only')
        await expect(job.locator('a')).to_have_attribute('href', link)
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.get_by_label('Your answer').fill('Red, please')
        await page.click('text=Save answer')
        await expect(job).to_contain_text('Red, please')
        await expect(page.locator('.job-questions')).to_have_count(0)
        await expect(page.locator('#jobs-view h2')).to_be_focused()
        assert jobs.all()[0]['questions'][0]['answer'] == 'Red, please'
        await page.click('text=Remove from this list')
        await expect(page.locator('#jobs-view .empty')).to_be_visible()
        assert jobs.all() == []


@pytest.mark.parametrize('width', [1280, 390])
async def test_projects_for_texted_jobs_are_chosen_and_a_job_can_be_stopped(tmp_path, width):
    class Going:
        stopped = []

        def busy(self):
            return [] if self.stopped else [job_id]

        def starting(self):
            return False

        def unsaved(self):
            return []

        async def removed(self, repo):
            self.dropped = repo

        async def stop(self, job):
            self.stopped.append(job)
            jobs.finish('Claude Code', job, 'stuck', [{'text': 'This job was stopped.'}], '')
            return 1
    async with opened_app(tmp_path, width=width) as app:
        jobs, page = Jobs(app.broker.agent_registry), app.page
        app.broker.jobs = jobs
        await page.click('.nav-item[data-view=jobs]')
        projects = page.locator('.job-projects')
        await expect(projects).to_have_attribute('open', '')  # open while there is none
        await projects.get_by_label('Add a project').fill('not a project')
        await projects.get_by_role('button', name='Add').click()
        await expect(page.locator('#notice')).to_contain_text('OWNER/NAME')
        await expect(projects.get_by_label('Add a project')).to_have_value('not a project')
        # A reload of the list while the answer is on its way keeps what was typed.
        answer = asyncio.Event()

        async def later(route):
            await answer.wait()
            await route.continue_()
        await page.route('**/api/job-project-add', later)
        await page.evaluate("document.querySelector('#notice').textContent = ''")
        await projects.get_by_role('button', name='Add').click()
        await page.click('#jobs-view >> text=Refresh')
        await expect(projects.get_by_role('button', name='Add')).to_be_enabled()
        answer.set()
        await expect(page.locator('#notice')).to_contain_text('OWNER/NAME')
        await expect(projects.get_by_label('Add a project')).to_have_value('not a project')
        await page.unroute('**/api/job-project-add')
        await projects.get_by_label('Add a project').fill('https://github.com/owner/Room-Finder')
        await projects.get_by_role('button', name='Add').click()
        await expect(projects.locator('.job-project')).to_contain_text('owner/Room-Finder')
        await expect(projects.get_by_label('Add a project')).to_have_value('')
        assert jobs.projects == ['owner/Room-Finder']
        await expect(projects).not_to_have_attribute('open', '')  # folded away once it has one
        await projects.locator('summary').click()
        job_id = jobs.start('Claude Code', 'Room-Finder: fix the search', 'fix the search in room finder')['job_id']
        app.broker.builder = Going()
        await page.click('#jobs-view >> text=Refresh')
        job = page.locator('.job')
        await expect(job).to_contain_text('What you asked for')
        await expect(job.locator('text=Remove from this list')).to_have_count(0)
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=str(tmp_path / 'jobs.png'))
        await job.locator('text=Stop this job').focus()
        await page.keyboard.press('Enter')
        await expect(job).to_contain_text('This job was stopped.')
        await expect(page.locator('#jobs-view h2')).to_be_focused()
        assert Going.stopped == [job_id]
        await projects.get_by_role('button', name='Remove owner/Room-Finder').focus()
        await page.keyboard.press('Enter')
        await expect(projects.locator('.job-project')).to_have_count(0)
        await expect(page.locator('#jobs-view h2')).to_be_focused()
        await expect(page.locator('#notice')).to_contain_text('If a job for it was going, it was stopped.')
        assert jobs.projects == []
        # Folded in, and then emptied from another window: the form to add one is there again.
        jobs.add_project('owner/Room-Finder')
        await page.click('#jobs-view >> text=Refresh')
        await expect(projects.locator('.job-project')).to_have_count(1)
        await expect(projects).not_to_have_attribute('open', '')
        jobs.remove_project('owner/Room-Finder')
        await page.click('#jobs-view >> text=Refresh')
        await expect(projects.get_by_label('Add a project')).to_be_visible()


async def test_jobs_gives_agents_their_colour_back_after_a_lost_connection(tmp_path):
    async with opened_app(tmp_path) as app:
        jobs = app.broker.jobs = Jobs(app.broker.agent_registry)
        jobs.start('local-agent', 'Fix it', '')
        await app.page.click('.nav-item[data-view=jobs]')
        who = app.page.locator('.job .asker b')
        await expect(who).to_have_class(re.compile(r'agent-\d'))
        await app.page.route('**/api/access', lambda route: route.abort())
        await app.page.click('#jobs-view >> text=Refresh')
        await expect(who).to_have_class('agent-own', timeout=15000)
        await app.page.unroute('**/api/access')
        await expect(who).to_have_class(re.compile(r'agent-\d'), timeout=15000)


async def test_saving_one_answer_keeps_what_was_typed_for_another(tmp_path):
    async with opened_app(tmp_path) as app:
        jobs = app.broker.jobs = Jobs(app.broker.agent_registry)
        job_id = jobs.start('local-agent', 'Fix it', '')['job_id']
        jobs.ask('local-agent', job_id, 'First?', '')
        jobs.ask('local-agent', job_id, 'Second?', '')
        await app.page.click('.nav-item[data-view=jobs]')
        answers = app.page.get_by_label('Your answer')
        await answers.nth(0).fill('One')
        await answers.nth(1).fill('Two, not saved yet')
        await app.page.locator('text=Save answer').nth(0).click()
        await expect(answers).to_have_count(1)
        await expect(answers).to_have_value('Two, not saved yet')


async def test_a_late_answer_does_not_bring_back_an_older_jobs_list(tmp_path):
    async with opened_app(tmp_path) as app:
        jobs = app.broker.jobs = Jobs(app.broker.agent_registry)
        jobs.start('local-agent', 'First', '')
        await app.page.click('.nav-item[data-view=jobs]')
        await expect(app.page.locator('.job')).to_have_count(1)
        held, go_on, seen = asyncio.Event(), asyncio.Event(), []

        async def hold_the_first(route):
            response = await route.fetch()
            seen.append(route)
            if len(seen) == 1:
                held.set()
                await go_on.wait()
            await route.fulfill(response=response)
        await app.page.route('**/api/jobs', hold_the_first)
        refresh = app.page.locator('#jobs-view >> text=Refresh')
        await refresh.click()
        await held.wait()
        jobs.start('local-agent', 'Second', '')
        await refresh.click()
        await expect(app.page.locator('.job')).to_have_count(2)
        async with app.page.expect_response('**/api/jobs'):
            go_on.set()
        await app.page.wait_for_timeout(200)
        await expect(app.page.locator('.job')).to_have_count(2)


@pytest.mark.parametrize('width', [1280, 390])
async def test_a_request_left_by_a_job_is_approved_later(tmp_path, width):
    async with opened_app(tmp_path, width=width) as app:
        jobs, page = Jobs(app.broker.agent_registry), app.page
        app.broker.jobs = jobs
        job_id = jobs.start('local-agent', 'Night <b>work</b>\u202e', '')['job_id']
        app.broker.agent_registry = None  # called without a token, so as the trusted agent
        for draft in ('draft-1', 'draft-2'):
            left = await app.broker.held.request('local-agent', job_id, 'gmail.send_draft', {'draft_id': draft})
            assert left['status'] == 'waiting', left
        jobs.finish('local-agent', job_id, 'done', [], '')
        await expect(page.locator('#approvals-view')).to_contain_text('“Night <b>work</b>[U+202E]”. The agent went on without waiting.')
        await page.click('text=Approve send')
        await page.click('.nav-item[data-view=jobs]')
        refresh = page.locator('#jobs-view >> text=Refresh')
        async with asyncio.timeout(10):
            while jobs.all()[0]['requests'][0]['status'] == 'waiting':
                await asyncio.sleep(0.02)
        await refresh.click()
        await expect(page.locator('.asked-for').nth(0)).to_have_text('Send an email: Done')
        await expect(page.locator('.asked-for').nth(1)).to_have_text('Send an email: Waiting Answer it in Approvals.')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.click('text=Remove from this list')
        await expect(page.locator('#jobs-view .empty')).to_be_visible()
        assert app.broker.approvals.pending_count() == 0


# The test browser draws 3D in software, which the app refuses by its name.
GRAPHICS_CHIP = """() => {
    const read = WebGL2RenderingContext.prototype.getParameter;
    WebGL2RenderingContext.prototype.getParameter = function (what) { return what === 37446 ? 'A real one' : read.call(this, what); };
}"""


@asynccontextmanager
async def opened_in_3d(tmp_path, **options):
    async with opened_app(tmp_path, **options) as app:
        await app.page.add_init_script(f'({GRAPHICS_CHIP})()')
        await app.page.emulate_media(reduced_motion='reduce')  # movement is slow without a graphics chip
        await app.page.set_viewport_size({'width': options.get('width', 1000), 'height': 620})
        await app.page.reload()
        await expect(app.page.locator('#map canvas')).to_be_attached(timeout=20000)
        app.page.set_default_timeout(20000)
        yield app


async def test_in_3d_doors_requests_and_access_follow_what_is_true(tmp_path):
    async with opened_in_3d(tmp_path) as app:
        page, card, slow = app.page, app.page.locator('#approval-card'), {'timeout': 20000}
        doors, labels = page.locator('.map-door'), page.locator('.map-request')
        # Reading mail needs no question, and the rest has a door of its own.
        await expect(doors).to_have_text(['Open', 'Asks'], **slow)
        await expect(page.locator('.map-agent')).to_have_attribute('aria-label', 'local-agent. May use without asking: Gmail. Asks first: Gmail.')
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', name, 90)) for name in ('gmail:send', 'a-key')]
        await expect(labels).to_have_count(2, **slow)
        await expect(doors).to_have_text(['Open'], **slow)
        await expect(page.locator('.map-service', has_text='API keys')).to_be_visible(**slow)
        # A label opens its request and answers nothing.
        await page.locator('#map').get_by_role('button', name='local-agent: “a-key”').press('Enter')
        await expect(card).to_contain_text('a-key', **slow)
        await expect(card.locator('h2')).to_be_focused(**slow)
        assert not any(task.done() for task in waiting)
        await card.get_by_role('button', name='Approve access').click()
        assert await asyncio.wait_for(waiting[1], 20) is True
        await expect(labels).to_have_count(1, **slow)
        # Every door closes at once in "ask every time", and nothing is claimed while the access is unknown.
        app.broker.set_mode('manual')
        assert await asyncio.wait_for(waiting[0], 20) is False
        await expect(doors).to_have_text(['Asks'], **slow)
        await page.route('**/api/*', lambda route: route.abort())
        await expect(doors).to_have_count(0, **slow)
        await page.unroute_all(behavior='wait')


async def test_the_gate_stays_in_place_from_one_page_to_the_next(tmp_path):
    async with opened_in_3d(tmp_path, width=1280) as app:
        page = app.page
        where = "() => document.querySelector('.map-agent').style.transform + document.querySelector('#panel').getBoundingClientRect().left"
        wide = await page.evaluate(where)
        await page.click('[data-view=activity]')
        beside = await page.evaluate(where)
        assert beside != wide  # with nothing waiting, the gate had the whole window
        for view in ('agents', 'jobs', 'activity'):
            await page.click(f'nav[aria-label=Main] [data-view={view}]')
            assert await page.evaluate(where) == beside
        await page.click('[data-view=approvals]')
        assert await page.evaluate(where) == wide


async def test_looking_around_in_3d_changes_only_the_view(tmp_path):
    async with opened_in_3d(tmp_path, width=1280) as app:
        page, home = app.page, app.page.get_by_role('button', name='Reset view')
        waiting = asyncio.create_task(app.broker.approvals.submit('local-agent', 'a-key', 90))
        await expect(page.locator('.map-request')).to_have_count(1, timeout=20000)
        where = '''async () => {
          for (let i = 0; i < 2; i++) await new Promise(requestAnimationFrame);  // labels move with the next picture
          return [...document.querySelectorAll('.map-agent, .map-service, .map-request')].map(label => label.style.transform).join(); }'''
        before = await page.evaluate(where)
        await expect(home).to_be_hidden()
        await page.mouse.move(120, 560)
        await page.mouse.down()
        await page.mouse.move(420, 500, steps=3)
        await page.mouse.up()
        turned = await page.evaluate(where)
        assert turned != before
        await page.mouse.wheel(0, -200)
        assert await page.evaluate(where) != turned
        # The labels work from there, and nothing was answered.
        await page.click('[data-view=activity]')
        await page.locator('.map-request').press('Enter')
        await expect(page.locator('#approval-card')).to_contain_text('a-key')
        assert not waiting.done()
        await home.press('Enter')
        assert await page.evaluate(where) == before
        await expect(home).to_be_hidden()
        await page.locator('.map-agent').press('ArrowLeft')
        assert await page.evaluate(where) != before
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.parametrize('away', ['flat', 'hidden'])
async def test_access_that_went_away_while_3d_was_not_shown_is_gone_when_it_returns(tmp_path, away):
    async with opened_in_3d(tmp_path) as app:
        await app.page.emulate_media(reduced_motion='no-preference')
        assert await app.page.evaluate('''async away => {
            for (const name of ['drawElements', 'drawArrays', 'drawElementsInstanced', 'drawArraysInstanced']) WebGL2RenderingContext.prototype[name] = () => {};
            const {createMap} = await import('/app/map.js'), target = document.createElement('div');
            target.id = 'map'; document.getElementById('map').remove(); document.body.append(target);
            const map = createMap(target, {onRequest() {}, onAgent() {}}), pause = time => new Promise(done => setTimeout(done, time));
            const agents = access => [{id: 'a', name: 'a', access}], doors = () => [...target.querySelectorAll('.map-door')].map(door => door.textContent + (door.hidden ? ' not drawn' : ''));
            map.update({agents: agents({'gmail:read': 'allow'}), services: [{id: 'gmail', label: 'Gmail', connected: true}], known: true, mode: 'auto', waiting: [], current: null, room: 0, height: 520});
            while (!target.querySelector('canvas')) await pause(50);
            const out = [doors().join(), map.used('a', 'gmail:read')];
            if (away === 'hidden') { target.style.display = 'none'; await pause(200); }
            else map.update({waiting: Array.from({length: 5}, (_, i) => ({id: 'r' + i, agent: 'a', credential: 'key-' + i, expires_at: new Date(Date.now() + 9e4).toISOString()}))});
            out.push(away === 'hidden' || !target.querySelector('canvas'));
            map.update({agents: agents({'gmail:read': 'ask'})});
            if (away === 'hidden') target.style.display = ''; else map.update({waiting: []});
            await pause(150); out.push(doors().join());
            return out;
        }''', away) == ['Open', True, True, 'Asks']


async def test_changing_pages_quickly_leaves_the_sheet_at_its_full_size(tmp_path):
    async with opened_app(tmp_path) as app:
        # From a page to the small sheet of Approvals, which shrinks it, and on before that has ended.
        sizes = await app.page.evaluate('''() => ['activity', 'approvals', 'connections'].map(view => {
          document.querySelector(`[data-view=${view}]`).click(); return document.getElementById('panel').offsetHeight; })''')
        assert sizes[2] == 860


async def test_too_much_for_3d_is_drawn_flat(tmp_path):
    async with opened_in_3d(tmp_path) as app:
        waiting = [asyncio.create_task(app.broker.approvals.submit('local-agent', 'key-0', 90))]
        await expect(app.page.locator('.deep .map-request[aria-pressed=true]')).to_have_count(1, timeout=20000)
        waiting += [asyncio.create_task(app.broker.approvals.submit('local-agent', f'key-{number}', 90)) for number in range(1, 5)]
        await expect(app.page.locator('.map-request')).to_have_count(5, timeout=20000)
        await expect(app.page.locator('.map-gate').first).to_be_attached(timeout=20000)
        await expect(app.page.locator('#map canvas')).to_have_count(0)
        # The 3D scene, which is gone, draws nothing more, not even the hop of a request that waits.
        await app.page.evaluate('''() => { window.draws = 0; const draw = WebGL2RenderingContext.prototype.drawElements;
          WebGL2RenderingContext.prototype.drawElements = function (...all) { window.draws++; return draw.apply(this, all); }; }''')
        await app.page.emulate_media(reduced_motion='no-preference')
        await app.page.wait_for_timeout(7000)
        assert await app.page.evaluate('window.draws') == 0
        await app.page.emulate_media(reduced_motion='reduce')
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        await expect(app.page.locator('#map canvas')).to_have_count(1, timeout=20000)


async def test_losing_the_graphics_leaves_a_working_flat_map(tmp_path):
    async with opened_in_3d(tmp_path) as app:
        await app.page.evaluate("document.querySelector('#map canvas').getContext('webgl2').getExtension('WEBGL_lose_context').loseContext()")
        await expect(app.page.locator('.map-gate')).to_have_count(2, timeout=20000)
        await expect(app.page.locator('#map canvas')).to_have_count(0)


async def test_in_3d_a_movement_ends_and_never_delays_access_that_went_away(tmp_path):
    async with opened_app(tmp_path) as app:
        assert await app.page.evaluate("""async () => {
            // Everything but the painting itself, which is slow without a graphics chip.
            for (const name of ['drawElements', 'drawArrays', 'drawElementsInstanced', 'drawArraysInstanced']) WebGL2RenderingContext.prototype[name] = () => {};
            const real = HTMLCanvasElement.prototype.getContext;
            HTMLCanvasElement.prototype.getContext = function (kind, options) { return real.call(this, kind, {...options, failIfMajorPerformanceCaveat: false}); };
            const {createWorld} = await import('/app/world.js'), canvas = document.createElement('canvas'); document.body.append(canvas);
            let quiet = false, frames = 0;
            const world = createWorld(canvas, {colors: {0: '#0a9a5c'}, dark: false, still: () => quiet, onFrame() { frames++; }, onLost() {}});
            const plan = (open, ids) => ({rows: [{id: 'a', color: '0'}], ends: [{id: 'gmail'}],
                lanes: [...(open ? [{key: 'open', agent: 'a', ends: ['gmail'], open: true}] : []), ...(ids.length ? [{key: 'ask', agent: 'a', ends: ['gmail'], open: false}] : [])],
                waiting: ids.map((id, place) => ({id, lane: 'ask', end: 'gmail', color: '0', place}))});
            const settled = async () => { const end = performance.now() + 9000; while (world.moving && performance.now() < end) await new Promise(done => setTimeout(done, 50)); return !world.moving; };
            const out = [];
            world.size(300, 200, {x: 10, y: 10, w: 280, h: 180}); world.set(plan(true, ['x', 'y']));
            world.answer('x', true); world.set(plan(true, ['y']));
            out.push(world.moving, await settled());
            world.answer('y', false); world.set(plan(true, []));
            out.push(world.moving && !!world.doorAt('ask'), await settled());  // its door stays until it has left
            await new Promise(done => setTimeout(done, 100)); out.push(!world.doorAt('ask'), !!world.doorAt('open'));
            world.use('open', 'gmail', '0'); world.set(plan(false, []), true);
            out.push(!world.moving, !world.doorAt('open'));
            // Turning on reduced motion ends a movement at once. What is at rest is not drawn over and over.
            const pause = time => new Promise(done => setTimeout(done, time));
            world.set(plan(true, []), true); world.use('open', 'gmail', '0'); await pause(100); out.push(world.moving);
            quiet = true; await pause(300); out.push(!world.moving);
            await pause(200); frames = 0; await pause(300); out.push(frames === 0); world.wake(); await pause(700); out.push(frames > 0 && frames < 8);
            return out;
        }""") == [True] * 12
