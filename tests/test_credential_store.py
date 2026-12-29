import dataclasses
import json
import pytest
from broker.credential_store import CredentialStore, CredentialDecryptionError


def test_store_and_retrieve_round_trip(tmp_path):
    path = tmp_path / "creds.json"
    store = CredentialStore(str(path), "master-pw")
    store.store("anthropic-api-key", "sk-ant-secret")
    assert store.retrieve("anthropic-api-key") == "sk-ant-secret"


def test_retrieve_missing_raises_keyerror(tmp_path):
    store = CredentialStore(str(tmp_path / "creds.json"), "pw")
    with pytest.raises(KeyError):
        store.retrieve("nope")


def test_delete_removes_credential(tmp_path):
    store = CredentialStore(str(tmp_path / "creds.json"), "pw")
    store.store("k", "v")
    store.delete("k")
    assert store.list_names() == []
    with pytest.raises(KeyError):
        store.delete("k")


def test_plaintext_never_on_disk(tmp_path):
    path = tmp_path / "creds.json"
    store = CredentialStore(str(path), "pw")
    store.store("k", "super-secret-value")
    raw = path.read_text()
    assert "super-secret-value" not in raw
    data = json.loads(raw)
    assert "salt" in data
    assert "nonce" in data["credentials"]["k"]
    assert "ciphertext" in data["credentials"]["k"]


def test_wrong_password_fails_to_decrypt(tmp_path):
    path = tmp_path / "creds.json"
    CredentialStore(str(path), "right-pw").store("k", "v")
    reopened = CredentialStore(str(path), "wrong-pw")
    with pytest.raises(CredentialDecryptionError):
        reopened.retrieve("k")


def test_salt_persists_across_instances(tmp_path):
    path = tmp_path / "creds.json"
    CredentialStore(str(path), "pw").store("k", "v")
    # New instance, same password, must decrypt existing data.
    assert CredentialStore(str(path), "pw").retrieve("k") == "v"


def test_store_uses_fresh_nonce_each_call(tmp_path):
    path = tmp_path / "creds.json"
    store = CredentialStore(str(path), "pw")
    store.store("k", "v")
    nonce1 = json.loads(path.read_text())["credentials"]["k"]["nonce"]
    store.store("k", "v")
    nonce2 = json.loads(path.read_text())["credentials"]["k"]["nonce"]
    assert nonce1 != nonce2


def test_concurrent_in_process_writes_preserve_credentials(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store = CredentialStore(str(tmp_path / 'credentials.json'), 'pw')
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda i: store.store(f'key-{i}', f'value-{i}'), range(12)))
    reopened = CredentialStore(str(tmp_path / 'credentials.json'), 'pw')
    for i in range(12):
        assert reopened.retrieve(f'key-{i}') == f'value-{i}'

def test_credential_rewrites_keep_private_file_permissions(tmp_path):
    import os,stat
    path=tmp_path/'creds.json'
    old=os.umask(0o022)
    try:
        store=CredentialStore(str(path),'pw')
        store.store('sample','value')
        assert stat.S_IMODE(path.stat().st_mode)==0o600
        store.store('sample','updated')
        assert stat.S_IMODE(path.stat().st_mode)==0o600
    finally: os.umask(old)


def older_file(path, values, password='pw'):
    """A file as AgentGate saved it before entries were tied to their names."""
    store = CredentialStore(str(path), password)
    del store._data['version']
    store.update(values)
    saved = json.loads(path.read_text())
    assert 'version' not in saved
    return saved


def rewrite(path, change):
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_renamed_and_swapped_entries_do_not_open(tmp_path):
    path = tmp_path / 'creds.json'
    CredentialStore(str(path), 'pw').update({'a': 'one', '__agentgate:gmail-oauth': 'private'})
    original = path.read_text()

    def rename(data):
        data['credentials']['harmless'] = data['credentials'].pop('__agentgate:gmail-oauth')

    def swap(data):
        entries = data['credentials']
        entries['a'], entries['__agentgate:gmail-oauth'] = entries['__agentgate:gmail-oauth'], entries['a']

    # Claiming to be an older file must not turn the check off.
    for change in (rename, swap, lambda data: (rename(data), data.pop('version')), lambda data: data.pop('version')):
        path.write_text(original)
        rewrite(path, change)
        with pytest.raises(CredentialDecryptionError):
            CredentialStore(str(path), 'pw').verify()


def test_older_file_opens_and_is_bound_once(tmp_path):
    path = tmp_path / 'creds.json'
    before = older_file(path, {'a': 'one', 'b': 'zwei \u00fc'})
    store = CredentialStore(str(path), 'pw')
    assert store.retrieve('a') == 'one' and not store.bound
    store.store('c', 'three')  # still a valid older file until it is bound
    assert CredentialStore(str(path), 'pw').retrieve('c') == 'three'
    store.bind_names()
    store.store('d', 'four')
    after = path.read_bytes()
    store.bind_names()
    assert path.read_bytes() == after and json.loads(after)['salt'] != before['salt']
    reopened = CredentialStore(str(path), 'pw')
    assert {name: reopened.retrieve(name) for name in reopened.list_names()} == {
        'a': 'one', 'b': 'zwei \u00fc', 'c': 'three', 'd': 'four'}
    # An entry kept from the old file cannot be put back, under any name.
    for name in ('a', 'b'):
        path.write_bytes(after)
        rewrite(path, lambda data: data['credentials'].update({name: before['credentials']['a']}))
        with pytest.raises(CredentialDecryptionError):
            CredentialStore(str(path), 'pw').verify()


def test_opening_the_vault_binds_it_and_a_failed_save_does_not_stop_the_broker(tmp_path, monkeypatch, capsys):
    from broker.main import open_vault
    path = tmp_path / 'creds.json'
    older_file(path, {'a': 'one'})
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        def full(*args):
            raise OSError('disk full')
        patch.setattr('broker.credential_store.os.fsync', full)
        assert open_vault(str(path), 'pw').retrieve('a') == 'one'
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]
    assert 'warning' in capsys.readouterr().err
    assert open_vault(str(path), 'pw').bound
    assert CredentialStore(str(path), 'pw').bound
    assert capsys.readouterr().err == ''


def test_a_link_to_the_vault_stays_a_link(tmp_path):
    from broker.main import build_broker
    from tests.test_main import _cfg
    (tmp_path / 'real').mkdir()
    real, link = tmp_path / 'real' / 'creds.json', tmp_path / 'link.json'
    older_file(real, {'a': 'one'})
    link.symlink_to(real)
    store = build_broker(dataclasses.replace(_cfg(tmp_path), credentials_path=str(link)), 'pw').store
    store.store('b', 'two')
    store.change_password('new')
    assert link.is_symlink() and link.resolve() == real
    assert CredentialStore(str(real), 'new').retrieve('b') == 'two'
    assert list((tmp_path / 'real').iterdir()) == [real]


def test_an_edit_writes_the_file_it_locked_even_if_the_link_moves(tmp_path, monkeypatch):
    from cli import commands
    from tests.test_main import _cfg
    first, second, link = tmp_path / 'first.json', tmp_path / 'second.json', tmp_path / 'link.json'
    for path in (first, second):
        CredentialStore(str(path), 'pw').store('a', path.name)
    link.symlink_to(first)
    before = second.read_bytes()

    def password(_):
        link.unlink()
        link.symlink_to(second)
        return 'pw'
    monkeypatch.setattr(commands, '_password', password)
    monkeypatch.setenv('AGENTGATE_CRED_VALUE', 'new')
    config = dataclasses.replace(_cfg(tmp_path), credentials_path=str(link))
    assert commands.run(['cred-store', 'b'], config=config) == 0
    assert second.read_bytes() == before
    assert CredentialStore(str(first), 'pw').retrieve('b') == 'new'


def test_a_vault_swapped_for_a_link_does_not_redirect_the_edit(tmp_path, monkeypatch):
    from cli import commands
    from tests.test_main import _cfg
    vault, other = tmp_path / 'vault.json', tmp_path / 'other.json'
    for path in (vault, other):
        CredentialStore(str(path), 'pw').store('a', path.name)
    before = other.read_bytes()

    def password(_):
        vault.unlink()
        vault.symlink_to(other)
        return 'pw'
    monkeypatch.setattr(commands, '_password', password)
    monkeypatch.setenv('AGENTGATE_CRED_VALUE', 'new')
    commands.run(['cred-store', 'b'], config=dataclasses.replace(_cfg(tmp_path), credentials_path=str(vault)))
    assert other.read_bytes() == before


def test_a_path_is_locked_exactly_as_it_is_opened(tmp_path, monkeypatch):
    from broker.process_lock import CredentialProcessLock
    from cli import commands
    from tests.test_main import _cfg
    (tmp_path / '~').mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('AGENTGATE_CRED_VALUE', 'new')
    config = dataclasses.replace(_cfg(tmp_path), credentials_path='~/vault.json')
    with CredentialProcessLock(str(tmp_path / '~' / 'vault.json') + '.broker.lock'):
        assert commands.run(['cred-store', 'b'], config=config, master_password='pw') == 1
    assert commands.run(['cred-store', 'b'], config=config, master_password='pw') == 0
    assert (tmp_path / '~' / 'vault.json').exists()


def test_an_older_name_that_is_not_text_still_opens(tmp_path):
    from broker.main import open_vault
    path = tmp_path / 'creds.json'
    older_file(path, {'caf\udce9': 'one', 'a': 'two'})
    assert open_vault(str(path), 'pw').bound
    assert CredentialStore(str(path), 'pw').retrieve('caf\udce9') == 'one'


def test_wrong_password_never_rewrites_an_older_file(tmp_path):
    from broker.config import ConfigError
    from broker.main import open_vault
    path = tmp_path / 'creds.json'
    older_file(path, {'a': 'one'})
    before = path.read_bytes()
    with pytest.raises(ConfigError):
        open_vault(str(path), 'wrong')
    assert path.read_bytes() == before


def test_file_from_a_newer_version_says_so(tmp_path):
    from broker.config import ConfigError
    from broker.main import open_vault
    path = tmp_path / 'creds.json'
    CredentialStore(str(path), 'pw').store('a', 'one')
    rewrite(path, lambda data: data.update(version=3))
    before = path.read_bytes()
    with pytest.raises(ConfigError, match='newer AgentGate'):
        open_vault(str(path), 'pw')
    assert path.read_bytes() == before
