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
    from broker.main import open_vault
    (tmp_path / 'real').mkdir()
    real, link = tmp_path / 'real' / 'creds.json', tmp_path / 'link.json'
    older_file(real, {'a': 'one'})
    link.symlink_to(real)
    store = open_vault(str(link), 'pw')
    store.store('b', 'two')
    store.change_password('new')
    assert link.is_symlink() and link.resolve() == real
    assert CredentialStore(str(real), 'new').retrieve('b') == 'two'
    assert list((tmp_path / 'real').iterdir()) == [real]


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
