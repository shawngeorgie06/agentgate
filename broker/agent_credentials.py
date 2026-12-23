"""Private files that hand a new agent credential to its agent process."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def credential_path(config, name: str) -> Path:
    registry = getattr(config, 'agents_path', None) or Path(config.credentials_path).parent / 'agents.sqlite3'
    return Path(registry).expanduser().parent / 'agent-credentials' / f'{name}.token'


def _prepare_directory(directory: Path) -> None:
    if directory.is_symlink():
        raise OSError('unsafe credential directory')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not directory.is_dir() or directory.stat().st_uid != os.getuid():
        raise OSError('unsafe credential directory')
    os.chmod(directory, 0o700)


def create(path: Path, token: str) -> None:
    """Write a first credential; an existing file is never overwritten."""
    _prepare_directory(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(token + '\n')
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def replace(path: Path, token: str, *, own_directory: bool = True) -> None:
    """Swap in a new credential in one step, so the agent reads either the old or the new one."""
    if own_directory:
        _prepare_directory(path.parent)
    fd, temporary = tempfile.mkstemp(prefix='.agentgate-token-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(token + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
