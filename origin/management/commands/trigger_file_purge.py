"""`python manage.py trigger_file_purge` - the `file-purge` cron's whole job (MIP-2281).

This container has no media volume, so it deletes nothing: it asks backend-django, which does,
with a signed call (`origin/services/file_purge.py`). `DJANGO_BASE_URL` is backend-django's
address (https, or its private `*.railway.internal` one); `DJANGO_SECRET_KEY` must be the same as
backend-django's, or the call answers 404.

No `--heartbeat` here, on purpose: backend-django records the `file-purge` heartbeat from the RUN
(or, while the switch is off, from this call), so a success means the work ran, not that it was
asked for. A refused or unreachable call exits non-zero, which marks the run failed in Railway.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

import requests
from django.core.management.base import BaseCommand, CommandError

from apis.settings import _is_private_host
from origin.services import file_purge

BASE_URL_ENV = "DJANGO_BASE_URL"
TIMEOUT_SECONDS = 30


class Command(BaseCommand):
    help = "Ask backend-django to run the file-deleting purges (signed call). Deletes nothing here."

    def handle(self, *args, **options):
        base = os.environ.get(BASE_URL_ENV, "").strip().rstrip("/")
        parts = urlsplit(base)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise CommandError(f"{BASE_URL_ENV} must be backend-django's http(s) URL.")
        if parts.scheme == "http" and not _is_private_host(parts.hostname):
            raise CommandError(f"{BASE_URL_ENV} is plaintext http:// to a public host: use https.")
        try:
            response = requests.post(
                f"{base}{file_purge.TRIGGER_PATH}",
                headers={"Authorization": f"Bearer {file_purge.make_token()}"},
                timeout=TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise CommandError(f"backend-django not reached: {type(exc).__name__}") from exc
        if response.status_code not in (200, 202):
            raise CommandError(f"backend-django answered {response.status_code}")
        answer = response.json()
        self.stdout.write(f"trigger_file_purge: {answer.get('status')} (mode {answer.get('mode')})")
