"""Keep requests from replacing the broker's own Authorization header."""


def own_auth(request):
    """Pass as ``auth=``. Without it, a login in ~/.netrc silently replaces the vault's token."""
    return request


# Answers that say a request was refused before anything was done. Others, such as 409 and 5xx, leave that open.
_REFUSED = frozenset({400, 401, 403, 404, 410, 412, 413, 422, 429})


def answered(error: Exception, status: int) -> Exception:
    """Note on ``error`` whether the service said that it did not carry out the request."""
    error.nothing_happened = status in _REFUSED
    error.status = status
    return error
