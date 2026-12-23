"""`GET /api/v2/app/versions/` (MIP-3562): the lowest version of each Genos app that still works.

The desktop and phone apps ask before anyone has signed in, and show "Update Genos" when they are
older than their entry. The answer is `{"desktop": {"minimum": "0.2.0"}, ...}`; an app without a
limit is left out, so with nothing set it is `{}`. The limits are the `MIN_APP_VERSION_*` settings:
empty by default, and anything that is not `major.minor.patch` is no limit, so a typing mistake
never stops an app.
"""

from __future__ import annotations

import logging
import re
from functools import cache

from django.conf import settings
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from origin.services.throttles import RecordedThrottleMixin

logger = logging.getLogger(__name__)

# The key in the answer, and the setting it comes from.
_APPS = (
    ("desktop", "MIN_APP_VERSION_DESKTOP"),
    ("iphone", "MIN_APP_VERSION_IPHONE"),
    ("android", "MIN_APP_VERSION_ANDROID"),
)
# `[0-9]`, not `\d`: the apps read ASCII digits only.
_VERSION = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}")

# Short, so a raised or removed limit reaches the apps within minutes.
_CACHE_CONTROL = "public, max-age=60"


@cache
def _limit(setting: str, value: str) -> str:
    """`value` if it is a version, else no limit. Cached so a mistake is logged once per process,
    not once per request."""
    if not value or _VERSION.fullmatch(value):
        return value
    # The name only: whatever was put there by mistake stays out of the logs.
    logger.warning("%s is not major.minor.patch, so it sets no limit", setting)
    return ""


class AppVersionsThrottle(RecordedThrottleMixin, AnonRateThrottle):
    """Per address. An app asks when it starts and a few times a day; the room is for many of them
    behind one address. With the cache down it allows: there is nothing here to guard."""

    scope = "app_versions"
    rate = "120/min"


class AppVersionsView(APIView):
    # Public: an app too old to sign in must still learn that. No token is read, so a stale one
    # cannot turn the answer into a 401.
    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [AppVersionsThrottle]

    def get(self, request):
        answer = {}
        for app, setting in _APPS:
            if minimum := _limit(setting, getattr(settings, setting, "")):
                answer[app] = {"minimum": minimum}
        return Response(answer, headers={"Cache-Control": _CACHE_CONTROL})
