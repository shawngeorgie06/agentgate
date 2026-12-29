"""The audit log's seals: what check() must notice, and what must not set it off."""
import json
import os
import random
import stat

import pytest

from broker import audit
from broker.audit import KEY_NAME, AuditLogger, open_log
from broker.config import Config
from broker.credential_store import CredentialStore
from broker.main import build_broker
from cli import commands

KEY = b'k' * 32


def write(logger, name='key'):
    logger.log(agent='a', credential_requested=name, policy_matched='p', decision='denied', mode='auto', token_expiry=None)


def filled(tmp_path, count=5):
    logger = AuditLogger(str(tmp_path / 'audit.log'), KEY)
    logger._begin()
    for number in range(1, count + 1):
        write(logger, f'key-{number}')
    return logger


def fresh(tmp_path):
    """As after a restart, with nothing in memory."""
    return AuditLogger(str(tmp_path / 'audit.log'), KEY)


def lines(tmp_path):
    return (tmp_path / 'audit.log').read_text().splitlines(keepends=True)


def put(tmp_path, rows):
    (tmp_path / 'audit.log').write_text(''.join(rows))


def problems(logger):
    return logger.check()['problems']


def test_an_untouched_log_has_no_problems_even_after_a_restart(tmp_path):
    logger = filled(tmp_path)
    write(fresh(tmp_path), 'later')
    found = fresh(tmp_path).check()
    assert found == {'available': True, 'checked': 6, 'unsealed': 0, 'since': logger.recent(6)[-1]['timestamp'],
                     'problems': [], 'more_problems': 0}
    assert problems(logger) == []
    assert [row['number'] for row in logger.recent(9)] == [6, 5, 4, 3, 2, 1]
    assert stat.S_IMODE((tmp_path / 'audit.log.end').stat().st_mode) == 0o600


@pytest.mark.parametrize('change', [
    lambda row: row.replace('key-3', 'key-9'), lambda row: row.replace('denied', 'approved'),
    lambda row: row.replace('"number": 3', '"number": 33'),
    lambda row: row.replace('{', '{"agent": "someone-else", ', 1),  # hidden when read, as the later name wins
    lambda row: row.replace('": "', '":  "', 1), lambda row: '[1, "seal"]\n', lambda row: '{"seal": 5, "number": 3}\n',
    lambda row: '{"seal": "\\u00e9", "number": 3}\n', lambda row: '[' * 100000 + '"seal"\n'])
def test_a_changed_record_is_found(tmp_path, change):
    logger, rows = filled(tmp_path), lines(tmp_path)
    put(tmp_path, [*rows[:2], change(rows[2]), *rows[3:]])
    for one in (logger, fresh(tmp_path)):
        found = problems(one)
        assert 'line 3: this record was changed' in found[0]
        # One edit is one problem, unless the record no longer says which one it was.
        assert found[1:] in ([], ['audit.log, line 4: record 3 is missing before this one.'])
    put(tmp_path, [*rows[:1], change(rows[2]), *rows[3:]])  # and one removed
    assert ['missing' in text for text in problems(logger)] == [False, True]
    for place in (0, 4):
        put(tmp_path, [*rows[:place], change(rows[2]), *rows[place + 1:]])
        assert 'this record was changed' in problems(logger)[0] and len(problems(logger)) <= 3


def test_removed_moved_and_added_records_are_found(tmp_path):
    logger, rows = filled(tmp_path), lines(tmp_path)
    for left, words in ((rows[3:], 'line 1: records 1 to 3 are missing before this one'),
                        (rows[:1] + rows[3:], 'records 2 to 3 are missing'),
                        (rows[:3], 'At the end of the log, records 4 to 5 are missing'),
                        ([], 'At the end of the log, records 1 to 5 are missing'),
                        ([rows[0], rows[0], *rows[1:]], 'record 1 is here again'),
                        ([*rows[:2], '{"agent": "a"}\n', *rows[2:]], 'line 3: this was not written by this AgentGate')):
        put(tmp_path, left)
        for one in (logger, fresh(tmp_path)):
            found = problems(one)
            assert len(found) == 1 and words in found[0]
    put(tmp_path, ['{"agent": "a"}\n', *rows])
    assert ['1 of the older records without a seal was added' in text for text in problems(logger)] == [True]
    stripped = [json.dumps({k: v for k, v in json.loads(row).items() if k not in ('number', 'seal')}) + '\n' for row in rows]
    put(tmp_path, [*stripped[:2], *rows[2:]])  # posing as records from before there were seals
    assert ['records 1 to 2 are missing' in text for text in problems(logger)] == [True, False]


def test_writing_on_does_not_cover_up_a_removal(tmp_path):
    logger = filled(tmp_path)
    put(tmp_path, lines(tmp_path)[:3])
    write(logger)
    write(fresh(tmp_path))
    assert ['records 4 to 5 are missing' in text for text in problems(fresh(tmp_path))] == [True]


def test_an_older_copy_put_back_while_running_is_found(tmp_path):
    logger = filled(tmp_path, 2)
    old = {name: (tmp_path / name).read_bytes() for name in ('audit.log', 'audit.log.end')}
    write(logger)
    for name, data in old.items():
        (tmp_path / name).write_bytes(data)
    assert 'At the end of the log, record 3 is missing' in problems(logger)[-1]
    write(logger)
    assert 'record 3 is missing' in problems(fresh(tmp_path))[0]


@pytest.mark.parametrize('end', [None, '{"number": 3, "seal": "00"}', '{"number": true}', 'null', '\xe9'])
def test_a_lost_end_is_reported_from_then_on(tmp_path, end):
    logger = filled(tmp_path)
    path = tmp_path / 'audit.log.end'
    path.unlink() if end is None else path.write_text(end)
    assert ['AgentGate still knew' in text for text in problems(logger)] == [True]
    assert 'missing or was changed' in problems(fresh(tmp_path))[0]
    write(fresh(tmp_path))
    write(fresh(tmp_path))
    assert ['numbers start again' in text for text in problems(fresh(tmp_path))] == [True]


def test_a_lost_end_is_put_right_while_running(tmp_path):
    logger = filled(tmp_path)
    (tmp_path / 'audit.log.end').unlink()
    write(logger)
    assert problems(logger) == problems(fresh(tmp_path)) == []


def test_an_end_put_back_alone_is_found(tmp_path):
    logger = filled(tmp_path, 1)
    old = (tmp_path / 'audit.log.end').read_bytes()
    write(logger), write(logger)
    (tmp_path / 'audit.log.end').write_bytes(old)
    assert 'older copy' in problems(fresh(tmp_path))[0] and 'older copy' in problems(logger)[0]


def test_a_crash_before_the_end_was_saved_is_not_a_problem(tmp_path):
    logger = filled(tmp_path)
    old = (tmp_path / 'audit.log.end').read_bytes()
    write(logger)
    (tmp_path / 'audit.log.end').write_bytes(old)
    assert problems(fresh(tmp_path)) == []
    write(fresh(tmp_path))
    assert problems(fresh(tmp_path)) == [] and fresh(tmp_path).recent(1)[0]['number'] == 7


def test_a_record_that_could_not_be_finished_is_taken_back(tmp_path, monkeypatch):
    logger, before = filled(tmp_path), lines(tmp_path)

    def full(*args):
        raise OSError('disk full')
    monkeypatch.setattr(audit.os, 'replace', full)
    with pytest.raises(OSError):
        write(logger)
    monkeypatch.undo()
    assert lines(tmp_path) == before
    write(logger)
    assert problems(logger) == [] and logger.recent(1)[0]['number'] == 6


def test_a_record_cut_short_does_not_spoil_the_next_one(tmp_path):
    logger = filled(tmp_path)
    with open(tmp_path / 'audit.log', 'a') as stream:
        stream.write('{"timestamp": "20')
    write(logger)
    assert logger.recent(1)[0]['number'] == 6
    assert ['cut short' in text for text in problems(logger)] == [True]


def test_only_the_records_that_are_gone_are_called_missing(tmp_path):
    logger, rows = filled(tmp_path, 9), lines(tmp_path)
    put(tmp_path, [rows[0], rows[2].replace('key-3', 'key-x'), rows[6].replace('key-7', 'key-x'), rows[8]])
    assert problems(logger)[-1] == 'audit.log, line 4: records 2, 4 to 6, 8 are missing before this one.'


def test_a_record_cut_short_does_not_hide_a_removal(tmp_path):
    filled(tmp_path, 1)
    with open(tmp_path / 'audit.log', 'a') as stream:
        stream.write(lines(tmp_path)[0].replace('"number": 1', '"number": 2')[:-20])
    logger = fresh(tmp_path)
    write(logger), write(logger)
    assert len(problems(logger)) == 1
    put(tmp_path, lines(tmp_path)[:2] + lines(tmp_path)[3:])
    assert ['record 2 is missing' in text for text in problems(logger)] == [False, True]


def test_records_from_before_there_were_seals_are_only_counted(tmp_path):
    path = str(tmp_path / 'audit.log')
    write(AuditLogger(path)), write(AuditLogger(path))
    store = CredentialStore(str(tmp_path / 'vault.json'), 'pw')
    logger = open_log(path, store)
    assert logger.check()['unsealed'] == 2 and problems(logger) == []
    write(logger)
    store.change_password('another password')
    again = open_log(path, CredentialStore(str(tmp_path / 'vault.json'), 'another password'))
    found = again.check()
    assert (found['checked'], found['unsealed'], found['problems']) == (1, 2, [])
    # Wiping everything does not pass for a log that never had seals.
    os.unlink(path), os.unlink(path + '.end')
    write(open_log(path, store))
    assert 'numbers start again' in problems(open_log(path, store))[0]


def test_seals_survive_moving_files_aside(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'MAX_BYTES', 700)
    monkeypatch.setattr(audit, 'KEEP', 3)
    logger = filled(tmp_path, 5)
    assert (tmp_path / 'audit.log.1').exists() and problems(logger) == []
    (tmp_path / 'audit.log.1').rename(tmp_path / 'elsewhere')
    assert 'missing' in problems(logger)[0]
    (tmp_path / 'elsewhere').rename(tmp_path / 'audit.log.1')
    for number in range(30):
        write(logger)
    assert logger.recent(1)[0]['number'] == 35 and logger.check()['checked'] < 35 and problems(logger) == []
    oldest = tmp_path / 'audit.log.3'
    kept = oldest.read_text()
    oldest.write_text(''.join(kept.splitlines(keepends=True)[1:]))
    for one in (logger, fresh(tmp_path)):
        assert ['is missing before this one' in text for text in problems(one)] == [True]
    oldest.write_text('{"agent": "a"}\n' + kept)
    assert ['without a seal was added' in text for text in problems(logger)] == [True]
    oldest.write_text(kept)
    assert problems(logger) == []
    (tmp_path / 'audit.log.2').unlink()
    assert 'are missing' in problems(logger)[0]


def test_records_from_before_seals_may_leave_with_the_oldest_files(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'MAX_BYTES', 700)
    monkeypatch.setattr(audit, 'KEEP', 3)
    plain = AuditLogger(str(tmp_path / 'audit.log'))
    for _ in range(12):
        write(plain)
    logger = AuditLogger(str(tmp_path / 'audit.log'), KEY)
    logger._begin()
    counts = []
    for _ in range(30):
        write(logger if len(counts) % 2 else fresh(tmp_path))
        found = fresh(tmp_path).check()
        assert found['problems'] == []
        counts.append(found['unsealed'])
    assert counts[0] == 12 and counts[-1] == 0


@pytest.mark.parametrize('step', ['.end', '.1'])
def test_a_crash_while_moving_a_full_file_aside_is_not_a_problem(tmp_path, monkeypatch, step):
    monkeypatch.setattr(audit, 'MAX_BYTES', 700)
    monkeypatch.setattr(audit, 'KEEP', 2)
    logger, real, crashed = filled(tmp_path, 1), os.replace, []

    class Crash(BaseException):
        pass

    def replace(source, target):
        real(source, target)
        if target.endswith(step) and (step == '.1' or (tmp_path / 'audit.log').stat().st_size >= 700):
            crashed.append(target)
            raise Crash
    for _ in range(25):
        monkeypatch.setattr(audit.os, 'replace', replace)
        try:
            write(logger)
        except Crash:
            monkeypatch.setattr(audit.os, 'replace', real)
            logger = fresh(tmp_path)
            assert problems(logger) == []
            write(logger)
        monkeypatch.setattr(audit.os, 'replace', real)
        assert problems(fresh(tmp_path)) == []
    assert crashed


def rows(path):
    for line in path.read_text().splitlines():
        try:
            yield json.loads(line)
        except ValueError:
            yield {}  # cut short


def check_starts(tmp_path, end):
    """The end file must name the first record of every file on disk, in order."""
    files = [tmp_path / f'audit.log.{n}' for n in (3, 2, 1)] + [tmp_path / 'audit.log']
    first = [next((row['number'] for row in rows(f) if 'number' in row), None) for f in files if f.exists()]
    assert len(end['starts']) == len(first)
    assert all(real in (saved, None) for saved, real in zip(end['starts'], first))  # None: only cut-short records


@pytest.mark.parametrize('cut_short', [False, True])
@pytest.mark.parametrize('seed', range(25))
def test_any_mix_of_crashes_and_errors_while_moving_files_is_survived(tmp_path, monkeypatch, seed, cut_short):
    chance = random.Random(seed)
    monkeypatch.setattr(audit, 'MAX_BYTES', 700)
    monkeypatch.setattr(audit, 'KEEP', 3)
    logger, real, broken = filled(tmp_path, chance.choice([1, 30])), os.replace, 0
    real_write = os.write

    def write_part(fd, data):
        if not chance.randrange(4):
            real_write(fd, data[:chance.randrange(1, len(data))])
            raise KeyboardInterrupt
        return real_write(fd, data)

    def found():
        # A record cut short is reported for as long as it is kept, but nothing may be called missing.
        return [text for text in problems(fresh(tmp_path))
                if not cut_short or 'cut short' not in text and 'record was changed' not in text]

    def replace(source, target):
        nonlocal broken
        fate = chance.choice(['fine'] * 3 + ['error', 'crash', 'crash after'])
        broken += fate != 'fine'
        if fate == 'error':
            raise OSError
        if fate == 'crash':
            raise KeyboardInterrupt
        real(source, target)
        if fate == 'crash after':
            raise KeyboardInterrupt
    for _ in range(60):
        monkeypatch.setattr(audit.os, 'replace', replace)
        if cut_short:
            monkeypatch.setattr(audit.os, 'write', write_part)
        done = False
        try:
            write(logger)
            done = True
        except OSError:
            pass  # refused, and nothing was recorded
        except KeyboardInterrupt:
            logger = fresh(tmp_path)
        monkeypatch.setattr(audit.os, 'replace', real)
        monkeypatch.setattr(audit.os, 'write', real_write)
        assert found() == []
        if done:
            check_starts(tmp_path, logger._saved_end())
    write(logger)
    check_starts(tmp_path, logger._saved_end())
    assert broken > 20 and found() == []


def test_a_log_that_cannot_be_read_still_takes_records(tmp_path):
    logger = filled(tmp_path, 1)
    (tmp_path / 'audit.log').chmod(0o200)
    write(logger), write(fresh(tmp_path))
    (tmp_path / 'audit.log').chmod(0o600)
    assert problems(logger) == [] and logger.check()['checked'] == 3


def test_a_crash_after_a_very_long_record_is_not_a_problem(tmp_path):
    logger = filled(tmp_path, 1)
    old = (tmp_path / 'audit.log.end').read_bytes()
    write(logger, 'x' * 300000)
    (tmp_path / 'audit.log.end').write_bytes(old)
    write(fresh(tmp_path))
    assert problems(fresh(tmp_path)) == [] and fresh(tmp_path).check()['checked'] == 3


def test_two_brokers_with_one_key_keep_one_count(tmp_path):
    first, second = filled(tmp_path, 1), fresh(tmp_path)
    for _ in range(3):
        write(first), write(second)
    assert first.check()['checked'] == 7 and problems(first) == problems(second) == []


def test_many_problems_are_counted_not_listed(tmp_path):
    logger = filled(tmp_path, 1)
    with open(tmp_path / 'audit.log', 'a') as stream:
        stream.write('x\n' * 50)
    found = logger.check()
    assert len(found['problems']) == 20 and found['more_problems'] == 30


def test_a_vault_that_cannot_be_saved_does_not_stop_the_log(tmp_path, monkeypatch, capsys):
    store = CredentialStore(str(tmp_path / 'vault.json'), 'pw')

    def full(*args, **kwargs):
        raise OSError('disk full')
    monkeypatch.setattr(store, 'store', full)
    logger = open_log(str(tmp_path / 'audit.log'), store)
    write(logger)
    assert 'seal' not in logger.recent(1)[0] and logger.check()['available'] is False
    assert 'could not set up the seal' in capsys.readouterr().err
    monkeypatch.undo()
    assert problems(open_log(str(tmp_path / 'audit.log'), store)) == []


def test_log_check_command(tmp_path, capsys):
    (tmp_path / 'policies.yaml').write_text('policies: []\n')
    config = Config.from_env({'POLICIES_PATH': str(tmp_path / 'policies.yaml'), 'STATE_PATH': str(tmp_path / 'mode.json'),
                              'LOGS_PATH': str(tmp_path / 'audit.log'), 'CREDENTIALS_PATH': str(tmp_path / 'vault.json')})
    CredentialStore(config.credentials_path, 'pw')
    assert commands.run(['log-check'], config=config, master_password='pw') == 1
    assert 'no seals yet' in capsys.readouterr().err
    broker = build_broker(config, 'pw')
    write(broker.audit), write(broker.audit)
    assert commands.run(['log-check'], config=config, master_password='wrong') == 1
    capsys.readouterr()
    assert commands.run(['log-check'], config=config, master_password='pw') == 0
    assert 'records checked: 2\nnothing was changed' in capsys.readouterr().out
    put(tmp_path, lines(tmp_path)[1:])
    assert commands.run(['log-check'], config=config, master_password='pw') == 1
    assert 'PROBLEM: audit.log, line 1: record 1 is missing' in capsys.readouterr().err
    assert broker.store.retrieve(KEY_NAME) not in (tmp_path / 'audit.log').read_text()
