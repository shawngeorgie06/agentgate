import dataclasses
import os
import subprocess
import sys
import pytest
from broker import main
from tests.test_main import _cfg

@pytest.mark.asyncio
async def test_keychain_startup_uses_private_provider_without_terminal(tmp_path,monkeypatch):
    cfg=dataclasses.replace(_cfg(tmp_path),master_password=None,escalation_timeout_seconds=60)
    calls=[]
    def read_password(helper,path):
        calls.append((helper,path));return 'sample-private-unlock'
    monkeypatch.setattr('broker.mac_keychain.read_password',read_password)
    monkeypatch.setattr(main,'open_terminal',lambda: (_ for _ in ()).throw(AssertionError('must not open terminal')))
    class ReachedBuild(Exception): pass
    def build(config,password,vault):
        assert password=='sample-private-unlock' and vault==str((tmp_path/'creds.json').resolve())
        raise ReachedBuild()
    monkeypatch.setattr(main,'build_broker',build)
    with pytest.raises(ReachedBuild):
        await main.run(cfg,keychain_helper='/sample/AgentGateKeychain')
    assert calls==[('/sample/AgentGateKeychain',str((tmp_path/'creds.json').resolve()))]

@pytest.mark.asyncio
async def test_missing_keychain_password_fails_before_opening_store(tmp_path,monkeypatch):
    cfg=dataclasses.replace(_cfg(tmp_path),master_password=None,escalation_timeout_seconds=60)
    def missing(*args): raise main.ConfigError('Unlock AgentGate in the app first.')
    monkeypatch.setattr('broker.mac_keychain.read_password',missing)
    monkeypatch.setattr(main,'build_broker',lambda *_: (_ for _ in ()).throw(AssertionError('no store on failed unlock')))
    with pytest.raises(main.ConfigError,match='Unlock AgentGate'):
        await main.run(cfg,keychain_helper='/sample/AgentGateKeychain')

@pytest.mark.asyncio
async def test_credential_alias_uses_same_single_process_lock(tmp_path):
    from broker.credential_store import CredentialStore
    from broker.process_lock import CredentialProcessLock
    cfg=_cfg(tmp_path)
    CredentialStore(cfg.credentials_path,'pw').store('sample','sample-value')
    alias=tmp_path/'alias.json'
    alias.symlink_to(cfg.credentials_path)
    cfg=dataclasses.replace(cfg,credentials_path=str(alias))
    with CredentialProcessLock(str(tmp_path/'creds.json')+'.broker.lock'):
        with pytest.raises(main.ConfigError,match='already running'):
            await main.run(cfg)


def test_vault_other_accounts_can_open_is_refused_with_the_fix(tmp_path):
    from broker.config import Config, ConfigError
    vault = tmp_path / 'my creds.json'
    main.CredentialStore(str(vault), 'pw').store('k', 'v')
    assert vault.stat().st_mode & 0o777 == 0o600
    main.open_vault(str(vault), 'pw')
    main.open_vault(str(tmp_path / 'missing.json'), 'pw')
    policies = tmp_path / 'policies.yaml'
    policies.write_text('policies: []')
    config = Config.from_env({'CREDENTIALS_PATH': str(vault), 'POLICIES_PATH': str(policies),
                              'LOGS_PATH': str(tmp_path / 'audit.log'), 'STATE_PATH': str(tmp_path / 'mode.json')})
    for mode in (0o640, 0o604):
        vault.chmod(mode)
        with pytest.raises(ConfigError) as refused:
            main.build_broker(config, 'pw')
        assert f"chmod 600 '{vault}'" in str(refused.value)
    vault.chmod(0o600)
    assert main.build_broker(config, 'pw').store.retrieve('k') == 'v'
    with pytest.raises(ConfigError, match='not a file'):
        main.open_vault(str(tmp_path), 'pw')


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS access lists')
def test_vault_shared_through_a_macos_access_list_is_refused(tmp_path):
    from broker.config import ConfigError
    vault = tmp_path / 'my creds.json'
    main.CredentialStore(str(vault), 'pw').store('k', 'v')
    subprocess.run(['chmod', '+a', 'everyone deny delete', str(vault)], check=True)
    subprocess.run(['chmod', '+a', 'everyone allow readattr,readextattr,readsecurity', str(vault)], check=True)
    main.open_vault(str(vault), 'pw')
    for entry in ('everyone allow read', 'nobody allow read,write', 'nobody allow writesecurity', 'everyone allow readattr,chown'):
        subprocess.run(['chmod', '-N', str(vault)], check=True)
        subprocess.run(['chmod', '+a', entry, str(vault)], check=True)
        assert vault.stat().st_mode & 0o777 == 0o600
        with pytest.raises(ConfigError) as refused:
            main.open_vault(str(vault), 'pw')
        assert f"chmod -N '{vault}'" in str(refused.value)
    subprocess.run(['chmod', '-N', str(vault)], check=True)
    main.open_vault(str(vault), 'pw')


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS access lists')
def test_vault_does_not_inherit_its_folders_access_list(tmp_path):
    import subprocess
    folder = tmp_path / 'shared'
    folder.mkdir()
    subprocess.run(['chmod', '+a', 'everyone allow read,file_inherit', str(folder)], check=True)
    (folder / 'other').touch()
    with open(folder / 'other') as other:
        assert main.access_list_allows(other.fileno())  # the folder does pass its list on
    vault = folder / 'creds.json'
    store = main.CredentialStore(str(vault), 'pw')
    main.open_vault(str(vault), 'pw')
    store.store('k', 'v')
    main.open_vault(str(vault), 'pw')
    store.change_password('new')
    main.open_vault(str(vault), 'new')


def test_vault_is_read_through_the_descriptor_that_was_checked(tmp_path, monkeypatch):
    vault = tmp_path / 'creds.json'
    main.CredentialStore(str(vault), 'pw').store('k', 'v')
    swapped = tmp_path / 'other.json'
    main.CredentialStore(str(swapped), 'pw').store('k', 'swapped')

    def swap_after_checking(fd):
        os.replace(swapped, vault)
        return False
    monkeypatch.setattr(main, 'access_list_allows', swap_after_checking)
    assert main.open_vault(str(vault), 'pw').retrieve('k') == 'v'


@pytest.mark.parametrize('content', ['', '{}', 'null', '[]'])
def test_damaged_vault_is_refused_and_left_alone(tmp_path, content):
    vault = tmp_path / 'creds.json'
    vault.write_text(content)
    vault.chmod(0o600)
    with pytest.raises(main.ConfigError, match='may be damaged'):
        main.open_vault(str(vault), 'pw')
    assert vault.read_text() == content
