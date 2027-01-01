"""JSON command interface for trusted local agents using the running broker."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx2 as httpx
from fastmcp import Client

from broker.config import ConfigError
from broker.http_auth import read_token_file


class AgentClientError(Exception):
    def __init__(self, reason: str, *, uncertain: bool = False):
        super().__init__(reason)
        self.uncertain = uncertain


def connection_reason(error: Exception) -> str:
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.ConnectError):
            return 'Cannot connect to the broker. Start it in another terminal and leave it running.'
        if isinstance(current, httpx.HTTPStatusError) and current.response.status_code in (401, 403):
            return 'Broker authentication rejected. Check that the client and broker use the same private token file.'
        current = current.__cause__ or current.__context__
    return 'Broker request failed. Check the broker terminal and authentication.'


def positive_number(value: str) -> float:
    import math
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('must be a finite positive number')
    return number


GITHUB_LISTS = (
    ('pulls', 'github.pulls', 'list pull requests'),
    ('pull-files', 'github.pull_files', "list a pull request's changed files and diffs"),
    ('pull-reviews', 'github.pull_reviews', "list a pull request's reviews"),
    ('pull-review-comments', 'github.pull_review_comments', 'list comments on lines of a pull request'),
    ('comments', 'github.comments', 'list comments on an issue or pull request'),
    ('workflow-runs', 'github.workflow_runs', 'list GitHub Actions runs for a commit'),
)
GITHUB_LIST_TOOLS = {name: tool for name, tool, _ in GITHUB_LISTS}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='AgentGate local agent commands; JSON results on stdout')
    parser.add_argument('--token-file', default='~/.config/agentgate/mcp-token')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--agent', help='optional identity assertion; must match the authenticated credential')
    parser.add_argument('--timeout', type=positive_number, default=330, help='request timeout in seconds; allow time for terminal approval')
    parser.add_argument('--account', help='name of an added Gmail, GitHub or Calendar account; see "accounts" (default: the main account)')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status', help='check the running broker')
    commands.add_parser('accounts', help='list the Gmail, GitHub and Calendar accounts you can use')
    search = commands.add_parser('search', help='search Gmail using Gmail query syntax')
    search.add_argument('query')
    search.add_argument('--limit', type=int, default=20)
    search.add_argument('--page-token')
    read = commands.add_parser('read', help='read a Gmail message')
    read.add_argument('message_id')
    draft = commands.add_parser('draft', help='create an unsent plain-text draft')
    draft.add_argument('--to', required=True)
    draft.add_argument('--subject', required=True)
    draft.add_argument('--cc', default='')
    draft.add_argument('--bcc', default='')
    draft.add_argument('--body-file', default='-', help='UTF-8 file, or - to read stdin (default)')
    send = commands.add_parser('send-draft', help='request a send; waits for approval in the broker terminal')
    send.add_argument('draft_id')
    github = commands.add_parser('github', help='read GitHub repositories, issues and pull requests, or request an issue or comment')
    github_commands = github.add_subparsers(dest='github_command', required=True)
    github_commands.add_parser('account', help='show the connected GitHub account')
    repos = github_commands.add_parser('repos', help='list repositories visible to the connected account')
    repos.add_argument('--per-page', type=int, default=30)
    repos.add_argument('--page', type=int, default=1)
    repo = github_commands.add_parser('repo', help='read one repository summary')
    repo.add_argument('owner')
    repo.add_argument('repo')
    read_file = github_commands.add_parser('read-file', help='read a UTF-8 repository file up to 1 MiB')
    read_file.add_argument('owner')
    read_file.add_argument('repo')
    read_file.add_argument('path')
    read_file.add_argument('--ref')
    issues = github_commands.add_parser('issues', help='list repository issues')
    issues.add_argument('owner')
    issues.add_argument('repo')
    issues.add_argument('--state', choices=('open', 'closed', 'all'), default='open')
    issues.add_argument('--limit', type=int, default=30)
    issues.add_argument('--page', type=int, default=1)
    for name, tool, text in GITHUB_LISTS:
        listing = github_commands.add_parser(name, help=text)
        listing.add_argument('owner')
        listing.add_argument('repo')
        if tool == 'github.pulls':
            listing.add_argument('--state', choices=('open', 'closed', 'all'), default='open')
        elif tool == 'github.workflow_runs':
            listing.add_argument('commit', help='full commit SHA')
        else:
            listing.add_argument('number', type=int)
        listing.add_argument('--limit', type=int, default=30)
        listing.add_argument('--page', type=int, default=1)
    pull = github_commands.add_parser('pull', help='read one pull request')
    pull.add_argument('owner')
    pull.add_argument('repo')
    pull.add_argument('number', type=int)
    comment = github_commands.add_parser('comment', help='request operator approval to comment on an issue or pull request')
    comment.add_argument('owner')
    comment.add_argument('repo')
    comment.add_argument('number', type=int)
    comment.add_argument('--body-file', default='-', help='UTF-8 file, or - to read stdin (default)')
    comment.add_argument('--request-id', required=True, help='stable URL-safe ID reused for retries of this comment')
    create_issue = github_commands.add_parser('create-issue', help='request operator approval to create one issue')
    create_issue.add_argument('owner')
    create_issue.add_argument('repo')
    create_issue.add_argument('title')
    create_issue.add_argument('--body-file', default='-', help='UTF-8 file, or - to read stdin (default)')
    create_issue.add_argument('--request-id', required=True, help='stable URL-safe ID reused for retries of this logical issue')
    jobs = commands.add_parser('jobs', help='report on a job the owner handed you')
    jobs_commands = jobs.add_subparsers(dest='jobs_command', required=True)
    job_list = jobs_commands.add_parser('list', help="list your jobs with the owner's answers")
    job_list.add_argument('job_id', nargs='?', default='', help='only this job')
    job_start = jobs_commands.add_parser('start', help='say that you are starting a job; prints its job_id')
    job_start.add_argument('title')
    job_start.add_argument('--goal', default='')
    job_ask = jobs_commands.add_parser('ask', help='leave a question for the owner and go on')
    job_ask.add_argument('job_id')
    job_ask.add_argument('question')
    job_ask.add_argument('--suggestion', default='', help='what you would do')
    job_request = jobs_commands.add_parser('request', help='ask for a change that the owner must approve, without waiting')
    job_request.add_argument('job_id')
    job_request.add_argument('tool', help='for example gmail.send_draft')
    job_request.add_argument('arguments', help="the tool's own arguments as one JSON object")
    job_finish = jobs_commands.add_parser('finish', help='report a job as done or stuck')
    job_finish.add_argument('job_id')
    job_finish.add_argument('outcome', choices=('done', 'stuck'))
    job_finish.add_argument('--result', action='append', default=[], metavar='TEXT', help='repeat for several results')
    job_finish.add_argument('--pull-request', action='append', default=[], metavar='URL',
                            help='pull request for the result at the same place; use "" for a result without one')
    job_finish.add_argument('--not-checked', default='', help='what you did not test')
    api = commands.add_parser('api', help='call an API with a stored key, which is never shown to you')
    api_commands = api.add_subparsers(dest='api_command', required=True)
    api_commands.add_parser('list', help='list usable keys with their addresses and methods')
    api_request = api_commands.add_parser('request', help='send one request; changes may wait for operator approval')
    api_request.add_argument('credential')
    api_request.add_argument('method', type=str.upper, choices=('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE'))
    api_request.add_argument('path', help='path added to the address shown by "api list"')
    api_request.add_argument('--query', action='append', default=[], metavar='NAME=VALUE', help='repeat for several values')
    api_request.add_argument('--body-file', help='UTF-8 JSON file, or - to read stdin')
    api_request.add_argument('--request-id', default='', help='stable URL-safe ID; required for changes that need approval')
    calendar = commands.add_parser('calendar', help='read Google Calendar, or ask to add, change or cancel an event or answer an invitation')
    calendar_commands = calendar.add_subparsers(dest='calendar_command', required=True)
    calendars = calendar_commands.add_parser('calendars', help='list calendars visible to the connected account')
    calendars.add_argument('--limit', type=int, default=50)
    calendars.add_argument('--page-token')
    events = calendar_commands.add_parser('events', help='list events between two RFC 3339 times with offsets')
    events.add_argument('time_min')
    events.add_argument('time_max')
    events.add_argument('--calendar-id', default='primary')
    events.add_argument('--query', default='')
    events.add_argument('--limit', type=int, default=25)
    events.add_argument('--page-token')
    freebusy = calendar_commands.add_parser('freebusy', help='show busy times between two RFC 3339 times with offsets')
    freebusy.add_argument('time_min')
    freebusy.add_argument('time_max')
    freebusy.add_argument('--calendar-id', action='append', dest='calendar_ids', help='repeat for several calendars (default: primary)')
    create_event = calendar_commands.add_parser('create-event', help='request operator approval to create one event, and to invite any guests to it')
    create_event.add_argument('summary')
    create_event.add_argument('start', help='RFC 3339 time with offset, or YYYY-MM-DD for an all-day event')
    create_event.add_argument('end', help='RFC 3339 time with offset, or YYYY-MM-DD (exclusive) for an all-day event')
    create_event.add_argument('--time-zone', default='')
    create_event.add_argument('--location', default='')
    create_event.add_argument('--description-file', help='UTF-8 file with the event description')
    create_event.add_argument('--guest', action='append', dest='guests', metavar='EMAIL',
                              help='email address to invite; repeat for several. Google emails each an invitation')
    create_event.add_argument('--calendar-id', default='primary')
    create_event.add_argument('--request-id', required=True, help='stable URL-safe ID reused for retries of this logical event')
    change_event = calendar_commands.add_parser('change-event', help='request operator approval to change one event without other people')
    change_event.add_argument('event_id')
    change_event.add_argument('--summary')
    change_event.add_argument('--start', help='RFC 3339 time with offset, or YYYY-MM-DD for an all-day event; needs --end')
    change_event.add_argument('--end', help='RFC 3339 time with offset, or YYYY-MM-DD (exclusive); needs --start')
    change_event.add_argument('--time-zone', default='')
    change_event.add_argument('--location', help='use an empty text to remove it')
    change_event.add_argument('--description-file', help='UTF-8 file with the new event description')
    cancel_event = calendar_commands.add_parser('cancel-event', help='request operator approval to cancel one event without other people')
    cancel_event.add_argument('event_id')
    for command in (change_event, cancel_event):
        command.add_argument('--calendar-id', default='primary')
        command.add_argument('--request-id', required=True, help='URL-safe ID for this one change; use a new one for the next')
    answer = calendar_commands.add_parser('answer', help='request operator approval to answer one invitation')
    answer.add_argument('event_id')
    answer.add_argument('answer', choices=('accepted', 'declined', 'tentative'))
    answer.add_argument('--request-id', required=True, help='URL-safe ID for this one answer; use a new one for the next')
    return parser


async def execute(args: argparse.Namespace) -> dict:
    token = read_token_file(args.token_file)
    values = {'agent': args.agent} if args.agent is not None else {}
    if args.command == 'status':
        tool, values = 'broker.status', {}
    elif args.command == 'accounts':
        tool = 'accounts.list'
    elif args.command == 'search':
        tool = 'gmail.search'
        values.update(query=args.query, limit=args.limit, page_token=args.page_token)
    elif args.command == 'read':
        tool = 'gmail.read'
        values.update(message_id=args.message_id)
    elif args.command == 'draft':
        tool = 'gmail.draft'
        try:
            body = sys.stdin.read() if args.body_file == '-' else Path(args.body_file).expanduser().read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            raise AgentClientError('Cannot read the draft body. Supply an existing UTF-8 file with --body-file, or provide the body on stdin.') from None
        values.update(to=args.to, subject=args.subject, cc=args.cc, bcc=args.bcc, body=body)
    elif args.command == 'github':
        if args.github_command == 'account':
            tool = 'github.account'
        elif args.github_command == 'repos':
            tool = 'github.repos'
            values.update(per_page=args.per_page, page=args.page)
        elif args.github_command == 'repo':
            tool = 'github.repo'
            values.update(owner=args.owner, repo=args.repo)
        elif args.github_command == 'read-file':
            tool = 'github.read_file'
            values.update(owner=args.owner, repo=args.repo, path=args.path, ref=args.ref)
        elif args.github_command == 'issues':
            tool = 'github.issues'
            values.update(owner=args.owner, repo=args.repo, state=args.state, limit=args.limit, page=args.page)
        elif args.github_command == 'pull':
            tool = 'github.pull'
            values.update(owner=args.owner, repo=args.repo, number=args.number)
        elif args.github_command in GITHUB_LIST_TOOLS:
            tool = GITHUB_LIST_TOOLS[args.github_command]
            values.update(owner=args.owner, repo=args.repo, limit=args.limit, page=args.page)
            values.update({key: getattr(args, key) for key in ('state', 'commit', 'number') if hasattr(args, key)})
        else:
            commenting = args.github_command == 'comment'
            tool = 'github.create_comment' if commenting else 'github.create_issue'
            try:
                body = sys.stdin.read() if args.body_file == '-' else Path(args.body_file).expanduser().read_text(encoding='utf-8')
            except (OSError, UnicodeError):
                raise AgentClientError(f'Cannot read the {"comment" if commenting else "issue body"}. Supply an existing UTF-8 file with --body-file, or provide the body on stdin.') from None
            values.update(owner=args.owner, repo=args.repo, body=body, request_id=args.request_id)
            values.update(number=args.number) if commenting else values.update(title=args.title)
    elif args.command == 'jobs':
        tool = f'jobs.{args.jobs_command}'
        if args.jobs_command == 'start':
            values.update(title=args.title, goal=args.goal)
        elif args.jobs_command == 'list':
            values.update(job_id=args.job_id)
        elif args.jobs_command == 'ask':
            values.update(job_id=args.job_id, question=args.question, suggestion=args.suggestion)
        elif args.jobs_command == 'request':
            try:
                arguments = json.loads(args.arguments)
            except ValueError:
                arguments = None
            if not isinstance(arguments, dict):
                raise AgentClientError('The arguments must be one JSON object, such as {"draft_id": "..."}.')
            values.update(job_id=args.job_id, tool=args.tool, arguments=arguments)
        elif args.jobs_command == 'finish':
            if len(args.pull_request) > len(args.result):
                raise AgentClientError('Give a --result for every --pull-request.')
            links = args.pull_request + [''] * (len(args.result) - len(args.pull_request))
            values.update(job_id=args.job_id, outcome=args.outcome, not_checked=args.not_checked,
                          results=[{'text': text, **({'pull_request': link} if link else {})}
                                   for text, link in zip(args.result, links)])
    elif args.command == 'api':
        if args.api_command == 'list':
            tool = 'api.list'
        else:
            tool = 'api.request'
            query = {}
            for item in args.query:
                name, separator, value = item.partition('=')
                if not separator:
                    raise AgentClientError('Write each --query as NAME=VALUE.')
                query.setdefault(name, []).append(value)
            body = None
            if args.body_file:
                try:
                    body = json.loads(sys.stdin.read() if args.body_file == '-' else Path(args.body_file).expanduser().read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    raise AgentClientError('Cannot read the request body. Supply UTF-8 JSON with --body-file.') from None
            values.update(credential=args.credential, method=args.method, path=args.path, query=query, body=body,
                          request_id=args.request_id)
    elif args.command == 'calendar':
        if args.calendar_command == 'calendars':
            tool = 'calendar.calendars'
            values.update(limit=args.limit, page_token=args.page_token)
        elif args.calendar_command == 'events':
            tool = 'calendar.events'
            values.update(time_min=args.time_min, time_max=args.time_max, calendar_id=args.calendar_id,
                          query=args.query, limit=args.limit, page_token=args.page_token)
        elif args.calendar_command == 'freebusy':
            tool = 'calendar.freebusy'
            values.update(time_min=args.time_min, time_max=args.time_max, calendar_ids=args.calendar_ids)
        elif args.calendar_command == 'cancel-event':
            tool = 'calendar.cancel_event'
            values.update(event_id=args.event_id, calendar_id=args.calendar_id, request_id=args.request_id)
        elif args.calendar_command == 'answer':
            tool = 'calendar.answer_invitation'
            values.update(event_id=args.event_id, answer=args.answer, request_id=args.request_id)
        else:
            changing = args.calendar_command == 'change-event'
            tool = 'calendar.change_event' if changing else 'calendar.create_event'
            description = None if changing else ''
            if args.description_file:
                try:
                    description = Path(args.description_file).expanduser().read_text(encoding='utf-8')
                except (OSError, UnicodeError):
                    raise AgentClientError('Cannot read the event description. Supply an existing UTF-8 file with --description-file.') from None
            values.update(summary=args.summary, start=args.start, end=args.end, time_zone=args.time_zone,
                          location=args.location, description=description, calendar_id=args.calendar_id,
                          request_id=args.request_id, **({'event_id': args.event_id} if changing else {}))
            if not changing and args.guests:
                values['guests'] = args.guests
    else:
        tool = 'gmail.send_draft'
        values.update(draft_id=args.draft_id)
    if args.account is not None:  # left out otherwise, so that this also works with an older broker
        values['account'] = args.account
    # The address is fixed to loopback so a URL option cannot forward the token.
    dispatched = False
    try:
        async with Client(f'http://127.0.0.1:{args.port}/mcp', auth=token, timeout=args.timeout) as client:
            dispatched = True
            result = (await client.call_tool(tool, values)).data
    except Exception as exc:
        raise AgentClientError(connection_reason(exc), uncertain=dispatched) from None
    return {'ok': True, 'data': result} if args.command == 'status' else result


def run(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error('--port must be between 1 and 65535')
    if args.account is not None and args.command in ('status', 'accounts', 'api', 'jobs'):
        parser.error('--account only applies to Gmail, GitHub and Calendar commands')
    if args.command == 'search' and not 1 <= args.limit <= 100:
        parser.error('--limit must be between 1 and 100')
    if args.command == 'github':
        if args.github_command == 'repos':
            if not 1 <= args.per_page <= 100:
                parser.error('--per-page must be between 1 and 100')
            if not 1 <= args.page <= 10000:
                parser.error('--page must be between 1 and 10000')
        if args.github_command == 'issues' or args.github_command in GITHUB_LIST_TOOLS:
            if not 1 <= args.limit <= 100:
                parser.error('--limit must be between 1 and 100')
            if not 1 <= args.page <= 10000:
                parser.error('--page must be between 1 and 10000')
    if args.command == 'calendar':
        if args.calendar_command == 'calendars' and not 1 <= args.limit <= 250:
            parser.error('--limit must be between 1 and 250')
        if args.calendar_command == 'events' and not 1 <= args.limit <= 100:
            parser.error('--limit must be between 1 and 100')
    uncertain = False
    try:
        result = asyncio.run(execute(args))
    except AgentClientError as exc:
        uncertain = exc.uncertain
        result = {'ok': False, 'reason': str(exc)}
    except ConfigError as exc:
        result = {'ok': False, 'reason': str(exc)}
    except (OSError, UnicodeError):
        uncertain = True
        result = {'ok': False, 'reason': 'Could not read a local file or connect to the broker.'}
    except Exception:
        uncertain = True
        # Client exceptions may include authentication headers or email content.
        result = {'ok': False, 'reason': 'Broker request failed. Check the broker terminal and authentication.'}
    except KeyboardInterrupt:
        uncertain = True
        result = {'ok': False, 'reason': 'Client interrupted.'}
    if uncertain and args.command in ('draft', 'send-draft'):
        result['notice'] = 'Check Gmail and the broker terminal before another attempt. Do not automatically retry; the operation may have completed.'
    if uncertain and args.command == 'github' and args.github_command in ('create-issue', 'comment'):
        result['notice'] = 'Check GitHub and the broker terminal before retrying. Reuse the same request ID, which never creates a duplicate; the issue or comment may have been created. Use a new ID only once you have confirmed that it was not.'
    if uncertain and args.command == 'api' and args.api_command == 'request' and args.method not in ('GET', 'HEAD'):
        result['notice'] = 'Check the service and the broker before retrying; the request may have been carried out. If you gave a request ID, reusing it never sends a duplicate.'
    if uncertain and args.command == 'calendar' and args.calendar_command == 'create-event':
        result['notice'] = 'Check Google Calendar and the broker terminal before retrying. Reuse the same request ID, which never creates a duplicate; the event may have been created. Use a new ID only once you have confirmed that it was not.'
    if uncertain and args.command == 'calendar' and args.calendar_command in ('change-event', 'cancel-event', 'answer'):
        result['notice'] = 'Check Google Calendar and the broker before retrying; the event may have been changed. Reusing the same request ID never sends it twice.'
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(run(sys.argv[1:]))
