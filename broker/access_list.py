"""macOS access lists, which let other accounts in on top of a file's normal permissions."""
from __future__ import annotations

import ctypes
import errno
import re
import sys
from contextlib import contextmanager

_ACL_TYPE_EXTENDED = 0x100
_NO_LIST = (errno.ENOENT, errno.ENOTSUP)  # no list, or a disk that has none
_ONLY_ABOUT = {'readattr', 'readextattr', 'readsecurity'}  # details about a file, not what is in it


def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.restype = libc.acl_init.restype = libc.acl_to_text.restype = ctypes.c_void_p
    libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.acl_set_fd_np.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    libc.acl_init.argtypes = [ctypes.c_int]
    libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    libc.acl_free.argtypes = [ctypes.c_void_p]
    ctypes.set_errno(0)
    return libc


@contextmanager
def _owned(libc, pointer):
    if not pointer:
        raise OSError(ctypes.get_errno(), 'could not read the access list')
    try:
        yield pointer
    finally:
        libc.acl_free(pointer)


def access_list_allows(fd: int) -> bool:
    """True when an access list lets anyone read or change the open file."""
    if sys.platform != 'darwin':
        return False
    libc = _libc()
    entries = libc.acl_get_fd_np(fd, _ACL_TYPE_EXTENDED)
    if not entries and ctypes.get_errno() in _NO_LIST:
        return False
    with _owned(libc, entries), _owned(libc, libc.acl_to_text(entries, None)) as text:
        # One entry a line: kind:id:name:number:allow or deny[,flags]:permissions
        allowed = [re.search(r':allow(?:,[a-z_,]+)?:(.*)$', line)
                   for line in ctypes.string_at(text).decode('utf-8', 'replace').splitlines()]
        return any(entry and not set(entry[1].split(',')) <= _ONLY_ABOUT for entry in allowed)


def clear_access_list(fd: int) -> None:
    """Drop the access list a new file inherits from its folder."""
    if sys.platform != 'darwin':
        return
    libc = _libc()
    with _owned(libc, libc.acl_init(1)) as empty:
        if libc.acl_set_fd_np(fd, empty, _ACL_TYPE_EXTENDED) != 0 and ctypes.get_errno() not in _NO_LIST:
            raise OSError(ctypes.get_errno(), 'could not clear the access list')
