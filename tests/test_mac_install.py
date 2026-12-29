import json
import plistlib
import subprocess
from pathlib import Path

import pytest

from broker.config import ConfigError
from broker.mac_install import build_app, build_notifier


def compiler(args, **kwargs):
    if args[0] == '/usr/bin/swiftc':
        Path(args[args.index('-o') + 1]).write_bytes(b'executable')
    return subprocess.CompletedProcess(args, 0, '', '')


def test_build_private_bundle_and_configuration(tmp_path):
    project = tmp_path / 'project'
    (project / 'native').mkdir(parents=True)
    (project / 'native/AgentGateKeychain.swift').write_text('sample')
    (project / 'native/OpenPage.swift').write_text('sample')
    app = build_app(project, tmp_path / 'config', tmp_path / 'AgentGate.app', runner=compiler)
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    assert info['CFBundleIdentifier'] == 'com.agentgate.app'
    assert info['CFBundleExecutable'] == 'AgentGateKeychain'
    settings = json.loads((app / 'Contents/Resources/settings.json').read_text())
    assert settings['project_dir'] == str(project)
    assert settings['port'] == 8765
    assert (app / 'Contents/MacOS/AgentGateKeychain').stat().st_mode & 0o777 == 0o700
    assert (app / 'Contents/Resources/settings.json').stat().st_mode & 0o777 == 0o600


def test_failed_update_preserves_existing_bundle(tmp_path):
    project = tmp_path / 'project'
    (project / 'native').mkdir(parents=True)
    (project / 'native/AgentGateKeychain.swift').write_text('sample')
    (project / 'native/OpenPage.swift').write_text('sample')
    app = build_app(project, tmp_path / 'config', tmp_path / 'AgentGate.app', runner=compiler)
    def fail(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, '', 'private secret diagnostics')
    with pytest.raises(ConfigError, match='compile') as error:
        build_app(project, tmp_path / 'config', app, runner=fail)
    assert 'private secret' not in str(error.value)
    assert (app / 'Contents/MacOS/AgentGateKeychain').read_bytes() == b'executable'


def test_the_notifier_is_a_separate_app_without_the_unlock_settings(tmp_path):
    project = tmp_path / 'project'
    (project / 'native').mkdir(parents=True)
    (project / 'native/AgentGateNotifier.swift').write_text('sample')
    (project / 'native/OpenPage.swift').write_text('sample')
    commands = []
    def record(args, **kwargs):
        commands.append(args)
        return compiler(args, **kwargs)
    app = build_notifier(project, tmp_path / 'config', tmp_path / 'AgentGate Notifier.app', runner=record)
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    assert (info['CFBundleIdentifier'], info['CFBundleName'], info['LSUIElement']) == ('com.agentgate.notifications', 'AgentGate', True)
    assert json.loads((app / 'Contents/Resources/settings.json').read_text()) == {
        'config_dir': str(tmp_path / 'config'), 'port': 8765}
    assert [Path(part).name for part in commands[0][1:3]] == ['main.swift', 'OpenPage.swift']
    assert 'UserNotifications' in commands[0] and 'Security' not in commands[0]
    assert 'com.agentgate.notifications' in commands[1]
    assert commands[-1][0].endswith('/lsregister') and commands[-1][1:] == ['-f', str(app)]
