"""The first text of a day: what happened in the night and what waits for the owner."""
import datetime as dt
import json

import pytest

from broker.agent_registry import AgentRegistry
from broker.audit import AuditLogger
from broker.brief import Night
from broker.jobs import Jobs

UTC = dt.timezone.utc
MORNING = dt.datetime(2027, 1, 2, 8, 5, tzinfo=UTC)


class Clock:
    now = MORNING - dt.timedelta(days=2)

    def __call__(self):
        return self.now


class Log:
    def __init__(self, *rows):
        self.rows, self.asked = rows, []

    def since(self, when):
        self.asked.append(when)
        return [dict(zip(('agent', 'credential_requested', 'decision'), row)) for row in self.rows]


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def jobs(tmp_path, clock):
    jobs = Jobs(AgentRegistry(tmp_path / 'agents.sqlite3'), clock)
    jobs.send_texts_to(7)
    clock.now = MORNING
    return jobs


def take(jobs, waiting=0, *rows):
    due = jobs.next_summary(UTC, Night(waiting, Log(*rows)))
    if due is None:
        return None
    jobs.mark_told(due[0])
    return due[1]


def job(jobs, title='Night work', finish=True):
    job_id = jobs.start('helper', title, '')['job_id']
    if finish:
        jobs.finish('helper', job_id, 'done', [], '')
    return job_id


def test_it_tells_what_was_done_and_what_waits_once_a_day(jobs, clock):
    job(jobs)
    text = take(jobs, 3, ('a', 'gmail:send', 'completed'), ('a', 'gmail.work:send', 'completed'), ('b', 'calendar:write', 'completed'),
                ('b', 'github:write', 'uncertain'), ('b', 'api:weather', 'uncertain'), ('a', 'gmail:read', 'expired'),
                # None of these is news: reading, the owner's own, and what led to the result above.
                ('a', 'gmail:read', 'completed'), ('operator', 'gmail:send', 'completed'), ('a', 'gmail:send', 'escalated'), ('a', 'gmail:send', 'approved'))
    assert text.startswith('AgentGate: good morning.\n1 job finished.\nWaiting for your approval: 3 requests.\n'
                           'Ran out without your answer: 1 request.\n'
                           'Not certain whether it worked: 1 request. Look in Activity before trying again.\n'
                           'Done by your agents: 2 emails sent, 1 calendar change.\n\n“Night work”: helper says it is done.')
    assert take(jobs, 3) is None
    job(jobs, 'Later')
    assert take(jobs, 3).startswith('AgentGate: 1 job finished.\n\n“Later”')
    clock.now += dt.timedelta(days=1)
    assert take(jobs, 1).startswith('AgentGate: good morning.\nWaiting for your approval: 1 request.\n')


def test_a_morning_without_news_has_no_text_and_is_over(jobs):
    job(jobs, 'Still going', finish=False)
    assert take(jobs) == ''
    assert take(jobs, 5) is None  # what comes later in the morning is announced as usual


def test_after_a_morning_without_news_a_job_has_its_ordinary_text(jobs, clock):
    assert take(jobs) == ''
    clock.now += dt.timedelta(minutes=30)
    job(jobs)
    assert take(jobs, 2).startswith('AgentGate: 1 job finished.')


def test_a_clock_that_is_set_back_brings_no_brief_again(jobs, clock):
    assert take(jobs, 1)
    clock.now += dt.timedelta(days=1)
    assert take(jobs, 1)
    clock.now = MORNING
    assert take(jobs, 1) is None
    assert take(Jobs(AgentRegistry(jobs.path.with_name('agents.sqlite3')), clock), 1) is None


def test_one_that_was_prepared_before_the_computer_slept_is_too_late(jobs, clock):
    job(jobs)
    ids, _text = jobs.next_summary(UTC, Night(1, Log()))
    assert jobs.on_time(ids, UTC)
    for later in dict(hours=4), dict(hours=14), dict(days=1):
        clock.now = MORNING + dt.timedelta(**later)
        assert not jobs.on_time(ids, UTC)
    clock.now = MORNING + dt.timedelta(hours=9)
    assert jobs.on_time(ids[:1], UTC)  # a job alone is still on time


@pytest.mark.parametrize('hour, due', [(3, False), (7, False), (8, True), (11, True), (12, False), (21, False)])
def test_it_comes_in_the_morning_only(jobs, clock, hour, due):
    clock.now = MORNING.replace(hour=hour)
    assert (take(jobs, 1) is not None) is due


def test_there_is_none_on_the_day_it_was_turned_on(jobs, clock):
    jobs.send_texts_to(None)
    jobs.send_texts_to(7)
    assert take(jobs, 1) is None
    clock.now += dt.timedelta(days=1)
    assert take(jobs, 1)


def test_one_turned_on_in_the_night_comes_the_same_morning(jobs, clock):
    clock.now = MORNING.replace(hour=1)
    jobs.send_texts_to(None)
    jobs.send_texts_to(7)
    clock.now = MORNING
    assert take(jobs, 1)


def test_it_waits_for_finished_jobs_like_any_other_text(jobs, clock):
    job(jobs)
    job(jobs, 'Other', finish=False)
    assert take(jobs, 1) is None
    clock.now += dt.timedelta(hours=1)
    assert 'good morning.\n1 job finished, 1 still going.' in take(jobs, 1)


def test_it_is_remembered_after_a_restart_and_comes_back_if_it_was_not_sent(jobs, clock):
    ids, _text = jobs.next_summary(UTC, Night(1, Log()))
    jobs.mark_told(ids)
    again = Jobs(AgentRegistry(jobs.path.with_name('agents.sqlite3')), clock)
    assert take(again, 1) is None
    jobs.not_told(ids)
    assert Jobs(AgentRegistry(jobs.path.with_name('agents.sqlite3')), clock).next_summary(UTC, Night(1, Log())) is not None
    assert take(jobs, 1) and take(jobs, 1) is None


def test_it_shows_new_questions_of_other_jobs_and_counts_old_ones(jobs, clock):
    clock.now = MORNING - dt.timedelta(days=1, hours=1)
    jobs.ask('helper', job(jobs, 'Old', finish=False), 'Forgotten?', '')
    clock.now = MORNING
    assert take(jobs) == ''
    clock.now += dt.timedelta(days=1)
    with_questions = job(jobs, 'New example.com', finish=False)
    for number in range(5):
        jobs.ask('helper', with_questions, f'Question {number}?', 'Yes')
    text = take(jobs)
    assert 'Older questions for you: 1. They are in Jobs.' in text and 'Forgotten' not in text
    assert '“New example .com”, from helper:\nAsks you: “Question 0?”\nIt would: “Yes”\nReply "answer ' in text
    assert 'Question 2?' in text and 'Question 3?' not in text and 'And 2 more questions.' in text


def test_questions_never_push_a_finished_job_out(jobs):
    for name in 'One', 'Two', 'Three', 'Four':
        job_id = job(jobs, name + ' ' + 'x' * 70, finish=False)
        for _ in range(3):
            jobs.ask('helper', job_id, 'q ' * 75, 'yes ' * 35)
        jobs.finish('helper', job_id, 'done', [], '')
    other = job(jobs, 'Other', finish=False)
    for _ in range(3):
        jobs.ask('helper', other, 'w ' * 75, 'no ' * 50)
    jobs.clock.now += dt.timedelta(hours=1)
    plain = jobs.next_summary(UTC)[1]
    text = take(jobs)
    assert 'New questions for you from other jobs: 3.' in text and len(text) <= 3950
    assert all(f'“{name} ' in text for name in ('One', 'Two', 'Three', 'Four') if f'“{name} ' in plain)


def test_a_question_of_a_job_in_the_text_is_not_asked_twice(jobs):
    job_id = job(jobs, finish=False)
    jobs.ask('helper', job_id, 'Blue?', '')
    jobs.finish('helper', job_id, 'done', [], '')
    assert take(jobs).count('Blue?') == 1


def test_the_night_begins_at_ten_on_this_clock(jobs):
    log = Log()
    jobs.next_summary(UTC, Night(0, log))
    assert log.asked == [dt.datetime(2027, 1, 1, 22, tzinfo=UTC)]


def test_an_unreadable_log_still_leaves_a_text(jobs):
    class Broken:
        def since(self, _when):
            raise PermissionError('private detail')
    _ids, text = jobs.next_summary(UTC, Night(2, Broken()))
    assert 'Waiting for your approval: 2 requests.\nThe activity of the night could not be read.' in text and 'private' not in text


def test_reading_the_log_holds_up_no_new_record(tmp_path, monkeypatch):
    log = AuditLogger(str(tmp_path / 'audit.log'))
    def record():
        log.log(agent='a', credential_requested='k', policy_matched='p', decision='approved', mode='auto', token_expiry=None)
    record()
    import broker.audit
    real = broker.audit._entry
    def slow(line):
        assert not log._lock.locked()
        return real(line)
    monkeypatch.setattr(broker.audit, '_entry', slow)
    assert len(log.since(MORNING - dt.timedelta(days=900))) == 1


def test_a_clock_that_was_set_back_hides_nothing(tmp_path):
    (tmp_path / 'audit.log.1').write_text('{"timestamp": "2027-01-01T22:05:00Z"}\n')
    (tmp_path / 'audit.log').write_text('{"timestamp": "2027-01-01T21:59:00Z"}\n')
    assert len(AuditLogger(str(tmp_path / 'audit.log')).since(dt.datetime(2027, 1, 1, 22, tzinfo=UTC))) == 1


def test_the_log_gives_what_came_since_over_all_its_files(tmp_path):
    path = tmp_path / 'audit.log'
    def rows(*hours):
        return ''.join(json.dumps({'timestamp': f'2027-01-02T{hour:02}:00:00Z', 'agent': str(hour)}) + '\n' for hour in hours)
    (tmp_path / 'audit.log.2').write_text(rows(1, 2))
    (tmp_path / 'audit.log.1').write_text(rows(3, 4))
    path.write_text('not json\n[]\n{"timestamp": 5}\n' + rows(5, 6))
    log = AuditLogger(str(path))
    def since(hour):
        return [row['agent'] for row in log.since(dt.datetime(2027, 1, 2, hour, tzinfo=UTC))]
    assert since(6) == ['6'] and since(4) == ['4', '5', '6'] and since(0) == ['1', '2', '3', '4', '5', '6'] and since(7) == []
    assert AuditLogger(str(tmp_path / 'none.log')).since(MORNING) == []
