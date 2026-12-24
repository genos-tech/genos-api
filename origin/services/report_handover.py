"""Reports that wait for Genos support (MIP-3629): the hand-over, and the email about it.

`run` is part of the `ops-alert-tick` cron (every 5 minutes), just before it mails:

1. A report for the team goes to support as well when it had no answer for 24 hours, when nobody in
   the team can answer it any more, or when the reported person is an owner or editor by now.
2. The Inbox requests of a team's report follow who may answer it today.
3. Each open report for support opens an `OpsAlert`, which the cron mails; again a day later while
   the report is still open.

Every step looks at what is true now, not at what the last run did: running twice changes nothing,
and the first run after a gap does all that is due.

The cron's service does not have `REPORT_AND_BLOCK_ENABLED`, so this does not read it. With no open
report, which is always so before the switch is first turned on, a run is one indexed query. Reports
that are open when the switch is turned off are still handed over and mailed.

PRIVACY. The email has the report's id, kind, reason and time. No name, no team, no word of the item
or of the reporter's note.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apis.request_id import describe_exception
from origin.models.common.content_report_models import ContentReport, ReportAudience, ReportStatus
from origin.models.common.ops_models import OpsAlert, OpsAlertKind
from origin.services import ops_alerts, report_notices
from origin.services.content_reports import alert_key, pass_on, team_manager_ids

logger = logging.getLogger(__name__)

TEAM_ANSWERS_WITHIN = timedelta(hours=24)
REMIND_AFTER = timedelta(hours=24)


def _why(report: ContentReport, managers: set, now: datetime) -> str:
    """Why support has to look at a team's report now; "" when it does not."""
    if report.reported_user_id in managers:
        return "about_a_manager"
    if not managers - {report.reporter_id}:
        return "nobody_can_answer"
    if report.created_at <= now - TEAM_ANSWERS_WITHIN:
        return "no_answer"
    return ""


def _look_after(report_id, managers: set, now: datetime) -> tuple[ContentReport | None, bool]:
    """One open report of a team: its requests, and the hand-over when that is due. The report if
    support has to look at it, and whether it was handed over just now."""
    with transaction.atomic():
        # Locked, so that an answer given meanwhile is not followed by a new request.
        report = (
            ContentReport.objects.select_for_update()
            .filter(pk=report_id, status=ReportStatus.OPEN)
            .first()
        )
        if report is None:
            return None, False
        report_notices.sync_requests(report, managers)
        if report.escalated_at is not None:
            return report, False
        why = _why(report, managers, now)
        if not why:
            return None, False
        pass_on(report, by=None, why=why, now=now)
        return report, True


def _tell_support(reports: list[ContentReport], now: datetime) -> int:
    told = set(
        OpsAlert.objects.filter(key__in=[alert_key(r.pk) for r in reports])
        .filter(Q(resolved_at__isnull=True) | Q(opened_at__gt=now - REMIND_AFTER))
        .values_list("key", flat=True)
    )
    new = [r for r in reports if alert_key(r.pk) not in told]
    for report in new:
        ops_alerts.raise_alert(
            OpsAlertKind.SECURITY,
            alert_key(report.pk),
            f"A report waits for Genos support: {report.kind}, {report.reason} ({report.pk})",
            {
                "report_id": str(report.pk),
                "report_kind": report.kind,
                "report_reason": report.reason,
                "reported_at": f"{report.created_at:%Y-%m-%d %H:%M} UTC",
            },
            now=now,
        )
    return len(new)


def run(*, now: datetime | None = None) -> tuple[int, int]:
    """`(reports handed over, alerts opened)`."""
    now = now or timezone.now()
    handed_over = 0
    for_support = []
    managers_of: dict = {}
    for report in ContentReport.objects.filter(status=ReportStatus.OPEN).order_by("created_at"):
        if report.audience == ReportAudience.SUPPORT:
            for_support.append(report)
            continue
        if report.team_id not in managers_of:
            managers_of[report.team_id] = team_manager_ids(report.team_id)
        try:
            waiting, new = _look_after(report.pk, managers_of[report.team_id], now)
        except Exception as exc:  # the others are still due; ERROR marks the cron's run as failed
            logger.error("report %s was not looked after: %s", report.pk, describe_exception(exc))
            continue
        if waiting is not None:
            for_support.append(waiting)
        handed_over += new
    return handed_over, _tell_support(for_support, now) if for_support else 0
