"""One Microsoft token acquisition, imported by everything that needs one.

Why this exists
---------------
There were seven hand-written copies of this across six files, each with its
own cache handling, its own file lock and its own error message. Six of the
seven had no retry and no bound at all.

That is not six bugs, it is one missing module. On 29 Nov the copy in
process_bounces was fixed, because that is the one that was failing: 24 of
85 runs died on a timeout reaching login.microsoftonline.com. The other six
copies were left exactly as they were, and on 6 Dec nightly_digest hung in
its own copy for 1,804 seconds of ACTIVE time and never finished.

Fixing the instance does nothing about the next instance. So: one function,
one place to fix, one place to test.

What it does differently from the copies
----------------------------------------
Retries the NETWORK failure, not the auth failure. A timeout reaching
Microsoft is transient and worth three attempts with a growing pause. An
expired refresh token is not: MSAL returns a result with no access_token
rather than raising, and no number of retries will produce one. Retrying it
just delays the alert that a human needs to re-authenticate.

Usage
-----
    from aggregator.ms_auth import get_ms_token, MSTokenExpired

    try:
        token = get_ms_token()
    except MSTokenExpired:
        ...  # a human must run scripts/test_ms_auth.py
"""
import logging
import os
import time

log = logging.getLogger(__name__)

DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 3.0      # seconds, multiplied by the attempt number


class MSTokenExpired(Exception):
    """The refresh token is gone. Only a human can fix this."""


def _config():
    """MS settings, from wherever this repo keeps them."""
    try:
        from outreach.outreach_config import (
            MS_CLIENT_ID, MS_AUTHORITY, MS_SCOPES, MS_TOKEN_FILE,
        )
        return MS_CLIENT_ID, MS_AUTHORITY, MS_SCOPES, MS_TOKEN_FILE
    except ImportError as e:
        raise RuntimeError("MS settings not importable: %s" % e) from e


def get_ms_token(scopes=None, attempts=DEFAULT_ATTEMPTS,
                 backoff=DEFAULT_BACKOFF, sleeper=time.sleep):
    """Return an access token, or raise.

    Raises MSTokenExpired when the cached refresh token is no longer valid,
    which a retry cannot fix. Re-raises the last network exception when
    Microsoft could not be reached in `attempts` tries.
    """
    import msal

    client_id, authority, default_scopes, token_file = _config()
    scopes = scopes or default_scopes

    cache = msal.SerializableTokenCache()
    if os.path.exists(token_file):
        try:
            with open(token_file) as fh:
                cache.deserialize(fh.read())
        except OSError as e:
            # An unreadable cache is not fatal: MSAL will simply find no
            # account and we raise MSTokenExpired, which is the truth.
            log.warning("token cache unreadable (%s): %s", token_file, e)

    app = msal.PublicClientApplication(client_id, authority=authority,
                                       token_cache=cache)
    accounts = app.get_accounts()
    if not accounts:
        raise MSTokenExpired(
            "no cached MS account - run: python3 scripts/test_ms_auth.py")

    result = None
    for attempt in range(attempts):
        try:
            result = app.acquire_token_silent(scopes, account=accounts[0])
            break
        except Exception as e:
            if attempt == attempts - 1:
                log.warning("MS token fetch failed after %d attempts: %s",
                            attempts, e)
                raise
            sleeper(backoff * (attempt + 1))

    if not result or "access_token" not in result:
        raise MSTokenExpired(
            "MS token expired - run: python3 scripts/test_ms_auth.py")

    if cache.has_state_changed:
        _save_cache(cache, token_file)

    return result["access_token"]


def _save_cache(cache, token_file):
    """Write the refreshed cache under a lock.

    Several jobs can refresh at the same moment; without the lock they
    interleave and the file ends up truncated, which looks exactly like an
    expired token on the next run.
    """
    try:
        import fcntl
        with open(token_file + ".lock", "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                with open(token_file, "w") as fh:
                    fh.write(cache.serialize())
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
    except OSError as e:
        # Not fatal: the token in hand still works for this run. But say so,
        # because silently not persisting means re-authenticating next time.
        log.warning("could not persist the MS token cache: %s", e)
