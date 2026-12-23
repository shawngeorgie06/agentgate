"""Keep requests from replacing the broker's own Authorization header."""


def own_auth(request):
    """Pass as ``auth=``. Without it, a login in ~/.netrc silently replaces the vault's token."""
    return request
