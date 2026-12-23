"""Keep the suite runnable off macOS."""
import os
import stat
import tempfile
from pathlib import Path


def pytest_configure(config):
    """Helper checks refuse binaries below a world-writable directory, which Linux's /tmp is; macOS's is private."""
    # They also refuse group-writable directories, which some Linux umasks create by default.
    os.umask(0o022)
    shared = Path(tempfile.gettempdir()).resolve()
    if any(path.stat().st_mode & stat.S_IWOTH for path in (shared, *shared.parents)):
        # Directly under home: an existing ~/.cache may itself be group-writable.
        root = Path.home() / '.agentgate-tests'
        root.mkdir(mode=0o700, exist_ok=True)
        os.environ.setdefault('PYTEST_DEBUG_TEMPROOT', str(root))
