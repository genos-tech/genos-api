"""The `file-purge` cron's whole job (MIP-2281): ask backend-django to run the file purges.

This container has no media volume, so it deletes nothing. It is a plain script and NOT a
`manage.py` command on purpose: loading Django's settings in production needs backend-django's
master secrets (`DJANGO_SECRET_KEY`, `JWT_SECRET_KEY`, the database URL), and a service that
only makes one HTTP call must not hold them. It reads two variables and nothing else:

  DJANGO_BASE_URL           backend-django's address (https, or its `*.railway.internal` one)
  FILE_PURGE_TRIGGER_TOKEN  the same value as on backend-django, used for this call only

backend-django records the `file-purge` heartbeat from the run (or, while its switch is off, from
this call). A refused or unreachable call exits non-zero, which marks the run failed in Railway.
The token is never printed.

Run: `python /app/scripts/trigger_file_purge.py`.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from urllib.parse import urlsplit

import requests

BASE_URL_ENV = "DJANGO_BASE_URL"
TOKEN_ENV = "FILE_PURGE_TRIGGER_TOKEN"
# The route, as `origin/services/file_purge.py` names it (a test keeps them equal).
TRIGGER_PATH = "/api/v2/internal/file-purge/"
TIMEOUT_SECONDS = 30
# The numbers of the last run, as `origin/services/file_purge.py` names them (a test keeps them equal).
COUNT_KEYS = ("seen", "selected", "deleted", "bytes_freed", "errors")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class TriggerError(Exception):
    """Why the call was not made or not accepted. The message never holds the token."""


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def trigger(environ: Mapping[str, str]) -> str:
    """Make the one call and return the line to print."""
    base = environ.get(BASE_URL_ENV, "").strip().rstrip("/")
    token = environ.get(TOKEN_ENV, "").strip()
    parts = urlsplit(base)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        raise TriggerError(f"{BASE_URL_ENV} must be backend-django's http(s) URL.")
    if parts.scheme == "http" and not (host in _LOOPBACK or host.endswith(".railway.internal")):
        raise TriggerError(f"{BASE_URL_ENV} is plaintext http:// to a public host: use https.")
    if not token:
        raise TriggerError(f"{TOKEN_ENV} is unset: nothing was asked.")
    try:
        response = requests.post(
            f"{base}{TRIGGER_PATH}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        code = response.status_code
    except Exception as exc:  # noqa: BLE001 - the type only: an error's text can quote the header
        raise TriggerError(f"backend-django not reached: {type(exc).__name__}") from None
    if code not in (200, 202):
        raise TriggerError(f"backend-django answered {code}")
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or answer.get("status") not in ("started", "off"):
        raise TriggerError(f"answered {code} with something else: check {BASE_URL_ENV}")
    line = f"trigger_file_purge: {answer.get('status')} (mode {answer.get('mode')})"
    last = answer.get("last_run")
    if isinstance(last, dict):
        # Counts only, each forced to an int: nothing else the server sends is printed.
        counts = " ".join(f"{key}={_count(last.get(key))}" for key in COUNT_KEYS)
        line += f"; last run: mode={str(last.get('mode', '?'))[:16]} {counts}"
    return line


def main() -> int:
    try:
        print(trigger(os.environ))
    except TriggerError as exc:
        print(f"trigger_file_purge: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
