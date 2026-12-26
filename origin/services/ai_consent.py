"""A person's yes, before the phone app first sends their data to a third-party AI (MIP-3489,
App Review 5.1.2(i)).

The answer is one row per person, with the version of the wording it was given to; a changed
wording asks again. Asked of the phone app only (its screens and the web pages it shows), and only
while `APP_AI_CONSENT_REQUIRED` is on: the web and the desktop app are not changed. "No" keeps the
person out of the AI features; everything else works.

It covers what the person asks AI to do. Indexing the workspace for search happens for all
content, whatever one person answers, and the wording must not say otherwise.
"""

from __future__ import annotations

import os
from typing import Any

from django.utils import timezone
from rest_framework import permissions
from rest_framework.exceptions import PermissionDenied

from origin.models.common.ai_consent_models import AiConsent
from origin.models.common.schedule_models import MemberSchedule
from origin.services import app_words
from origin.views.utils.request_validators import as_uuid

# The wording the app shows. It is a draft until the lawyer has approved it; bump this when it
# changes in a way that needs a new yes.
VERSION = "2026-12-draft-1"
CODE = "ai_consent_required"
MESSAGE = "Allow AI in the Genos app to use this."

_TRUE = frozenset({"1", "true", "yes", "on"})


def is_required() -> bool:
    return os.environ.get("APP_AI_CONSENT_REQUIRED", "").strip().lower() in _TRUE


def has_agreed(user) -> bool:
    return AiConsent.objects.filter(user=user, agreed=True, version=VERSION).exists()


def record(user, *, agreed: bool) -> None:
    AiConsent.objects.update_or_create(
        user=user,
        defaults={"agreed": agreed, "version": VERSION, "ts_decided": timezone.now()},
    )
    if not agreed and is_required():
        _stop_scheduled_ai(user)


def _stop_scheduled_ai(user) -> None:
    """A no also holds for what runs by itself: a report with an AI part goes on without it, and
    one that is only AI is paused. Turning either on again in the app asks first."""
    from origin.services.schedule_jobs import JOBS  # noqa: PLC0415 - imports every job
    from origin.services.schedules import PAUSE_MANUAL  # noqa: PLC0415 - imports every job

    for row in MemberSchedule.objects.filter(user=user, enabled=True):
        spec = JOBS.get(row.job)
        if spec is None or not spec.ai_applies(row.params):
            continue
        without = {**(row.params or {}), "ai_sentences": False}
        if "ai_sentences" in (row.params or {}) and not spec.ai_applies(without):
            row.params = without
            row.save(update_fields=["params", "ts_updated_at"])
        else:
            row.enabled, row.paused_reason, row.next_run_at = False, PAUSE_MANUAL, None
            row.save(update_fields=["enabled", "paused_reason", "next_run_at", "ts_updated_at"])


def allows(request) -> bool:
    """Whether this request may use AI: only an app request of a person without a yes may not."""
    return not (is_required() and app_words.from_app(request)) or has_agreed(request.user)


def check(request) -> None:
    """Refuse a request that may not use AI. Raises `PermissionDenied`."""
    if not allows(request):
        raise PermissionDenied({"error": MESSAGE, "code": CODE})


def check_schedule(
    request, *, job: Any = None, params: Any = None, schedule_id: Any = None
) -> None:
    """A schedule whose report is made by AI is AI use like any other. Call it where a request
    makes, changes, starts or runs one. With `schedule_id`, what is judged is that schedule as it
    will be: `job` and `params` are what the request changes, and the rest comes from the row.
    Another person's id reads nothing."""
    if not (is_required() and app_words.from_app(request)):
        return
    from origin.services.schedule_jobs import JOBS  # noqa: PLC0415 - imports every job

    if schedule_id is not None:
        row = (
            MemberSchedule.objects.filter(user_id=request.user.pk, pk=as_uuid(schedule_id))
            .values_list("job", "params")
            .first()
        )
        if row is None:
            return
        job = row[0] if job is None else job
        params = row[1] if params is None else params
    spec = JOBS.get(job) if isinstance(job, str) else None
    if spec is not None and spec.ai_applies(params if isinstance(params, dict) else {}):
        check(request)


class AppAiConsent(permissions.BasePermission):
    """For a view whose request sends content to an AI. List it after `IsAuthenticated`."""

    def has_permission(self, request, view) -> bool:
        check(request)
        return True
