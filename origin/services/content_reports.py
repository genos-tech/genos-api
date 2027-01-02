"""Report a message, a comment, a note, a person or an assistant answer (MIP-3627).

WHO ANSWERS. The owner and the editors of the team the item belongs to, or Genos support. A report
goes to support when its reason is one for support (`REPORT_REASONS_TO_SUPPORT`: threats and sexual
content), when the reporter asks for that, when it is about an owner or editor, when nobody
else in the team could answer it, when our own records do not say who wrote the item, and always for
an assistant answer. A report for the team can also be passed on to support (`escalated_at`): by
the reporter, or after 24 hours without an answer (`report_handover`). Support sees it as well when
nobody in the team can answer it any more.

WHO MAY READ ONE. `readable_reports`, and nothing else: every read and every answer starts from it.
The reported person never may, whatever their role. To anybody else a report does not exist.

WHAT AN ANSWER DOES. `answer` only closes the report ("nothing had to change", or "handled", such as
after the person was removed from the team). `delete_item` deletes the reported item and closes it.

WHO IS TOLD. The people of the team who may answer get a request in their Inbox, and the reporter is
told how it ended. Somebody whose content was deleted is told that, never that it was reported
(`report_notices`).

WHAT IS KEPT. See `models/common/content_report_models.py`. The private words are only in
`ContentReportText`; the security log gets the report's id.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, UUIDField, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportAudience,
    ReportKind,
    ReportOutcome,
    ReportReason,
    ReportStatus,
)
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.services import ops_alerts, report_notices
from origin.services.member_roles import EDITOR
from origin.services.realtime_push import push_inbox_changed
from origin.services.report_and_block import NotFound, Refused
from origin.services.reported_item_delete import delete_reported_item, same_item
from origin.services.reported_items import ReportedItem, find_item
from origin.services.security_events import record_security_event

REPORTS_PER_DAY = 20
# One page of a list of reports. The icon number counts the first, as the app does.
PAGE_SIZE = 50
MAX_NOTE_CHARS = 1000

# What a person can answer. `ITEM_DELETED` is not here: only `delete_item` sets it.
ANSWERS = (ReportOutcome.KEPT, ReportOutcome.HANDLED)


# ── who answers, who reads ───────────────────────────────────────────────────────────────────────


def is_support(user) -> bool:
    return bool(user.is_authenticated and user.is_staff)


def goes_to_support(report: ContentReport) -> bool:
    return report.audience == ReportAudience.SUPPORT or report.escalated_at is not None


def waiting_for_support(user_ids) -> dict[str, list]:
    """`{user id: ids of the open reports in their support list}` (`in_queue`, its first page) for
    these people of Genos support. One query however many they are."""
    rows = list(
        ContentReport.objects.filter(_for_support(), status=ReportStatus.OPEN)
        .order_by("-created_at", "-pk")
        .values_list("pk", "reported_user_id")[: PAGE_SIZE * 4]
    )
    return {
        str(user): [pk for pk, reported in rows if str(reported) != str(user)][:PAGE_SIZE]
        for user in user_ids
    }


def _signal_support(report: ContentReport) -> None:
    """Tell the open apps of Genos support that a report came their way (MIP-4301): the live "your
    Inbox changed", which carries ids only. Their app reads its list again. Nothing from a service
    that cannot reach genos-sockets."""
    support = CustomUser.objects.filter(is_staff=True, is_deleted=False)
    for user_id in support.values_list("pk", flat=True):
        if user_id != report.reported_user_id:
            push_inbox_changed(user_id)


def team_manager_ids(team_id) -> set:
    """The owner and editors of a live team whose accounts are live."""
    owner = CustomUser.objects.filter(
        pk__in=TeamMaster.objects.filter(team_id=team_id, is_deleted=False).values("owner_id"),
        is_deleted=False,
    )
    editors = CustomUser.objects.filter(
        pk__in=TeamMembers.objects.filter(
            team_id=team_id, team__is_deleted=False, member_role=EDITOR, is_deleted=False
        ).values("attendee_id"),
        is_deleted=False,
    )
    return {*owner.values_list("pk", flat=True), *editors.values_list("pk", flat=True)}


def _is_for_support(reason: str) -> bool:
    return reason in settings.REPORT_REASONS_TO_SUPPORT


def _audience(item: ReportedItem, reporter, *, reason: str, to_support: bool) -> str:
    if _is_for_support(reason):
        return ReportAudience.SUPPORT
    # The team never gets a report of an answer, also when somebody asked for it.
    if item.kind == ReportKind.ASSISTANT_ANSWER:
        return ReportAudience.SUPPORT
    if to_support or item.team_id is None or item.author_id is None:
        return ReportAudience.SUPPORT
    managers = team_manager_ids(item.team_id)
    if item.author_id in managers or not managers - {reporter.pk}:
        return ReportAudience.SUPPORT
    return ReportAudience.TEAM


def _somebody_in_the_team_can_answer() -> Exists:
    """For a query of reports: is there an owner or editor who is neither the reporter nor the
    reported person? The same people as `team_manager_ids`."""
    nobody = Value(uuid.UUID(int=0), output_field=UUIDField())
    owns = TeamMaster.objects.filter(
        team_id=OuterRef(OuterRef("team_id")), is_deleted=False, owner_id=OuterRef("pk")
    )
    edits = TeamMembers.objects.filter(
        team_id=OuterRef(OuterRef("team_id")),
        team__is_deleted=False,
        attendee_id=OuterRef("pk"),
        member_role=EDITOR,
        is_deleted=False,
    )
    return Exists(
        CustomUser.objects.filter(Exists(owns) | Exists(edits), is_deleted=False)
        .exclude(pk=Coalesce(OuterRef("reporter_id"), nobody))
        .exclude(pk=Coalesce(OuterRef("reported_user_id"), nobody))
    )


def _for_the_team(user) -> Q:
    """Reports for a team `user` owns or edits, except their own."""
    managed = TeamMaster.objects.filter(is_deleted=False).filter(
        Q(owner_id=user.pk)
        | Exists(
            TeamMembers.objects.filter(
                team_id=OuterRef("team_id"),
                attendee_id=user.pk,
                member_role=EDITOR,
                is_deleted=False,
            )
        )
    )
    return Q(audience=ReportAudience.TEAM, team_id__in=managed.values("team_id")) & ~Q(
        reporter_id=user.pk
    )


def _for_support() -> Q:
    return (
        Q(audience=ReportAudience.SUPPORT)
        | Q(escalated_at__isnull=False)
        | ~Q(_somebody_in_the_team_can_answer())
    )


def readable_reports(user) -> QuerySet[ContentReport]:
    """The reports `user` may read and answer: the one rule for it.

    * Never one about themselves, also as owner, editor or support.
    * A report for the team: its owner and editors, except the one who sent it.
    * A report for support, passed on to support, or that nobody in its team can answer any more:
      Genos support (a staff account)."""
    if not user.is_authenticated:
        return ContentReport.objects.none()
    allowed = _for_the_team(user)
    if is_support(user):
        allowed |= _for_support()
    return ContentReport.objects.filter(allowed).exclude(reported_user_id=user.pk)


def in_queue(user, queue: str) -> QuerySet[ContentReport]:
    """The readable reports in one of the two lists a person of Genos support can have: "team", as
    an owner or editor, and "support". A report can be in both."""
    reports = readable_reports(user)
    if queue == ReportAudience.TEAM:
        return reports.filter(_for_the_team(user))
    return reports.filter(_for_support()) if is_support(user) else reports.none()


# ── report ───────────────────────────────────────────────────────────────────────────────────────


def _clean_note(note: Any) -> str:
    if note is None:
        return ""
    if not isinstance(note, str):
        raise Refused("`note` must be text.")
    note = note.strip()
    if len(note) > MAX_NOTE_CHARS:
        raise Refused(f"The note may be at most {MAX_NOTE_CHARS:,} characters.")
    return note


def _add_question(report: ContentReport, question: str) -> None:
    """The reporter agreed to send the question with an answer they had reported without it."""
    words = ContentReportText.objects.filter(report=report).first()
    if words is None or not words.item_copy:
        return
    copy = json.loads(words.item_copy)
    if "question" not in copy:
        copy["question"] = question
        words.item_copy = json.dumps(copy, ensure_ascii=False)
        words.save(update_fields=["item_copy"])


def send_report(
    user, *, item: Any, reason: Any, note: Any = None, to_support: bool = False
) -> tuple[ContentReport, bool]:
    """`(report, created)`. A second report of the same item while the first is open is the first; it
    passes the first on to support when a new one would go there. When only its reason is one for
    support, the first takes that reason and the new note, and the team does not answer it any
    more."""
    if reason not in ReportReason.values:
        raise Refused(f"`reason` must be one of: {', '.join(ReportReason.values)}.")
    note = _clean_note(note)
    found = find_item(user, item)
    if found.author_id == user.pk:
        raise Refused("This is your own.", code="own_item")
    audience = _audience(found, user, reason=reason, to_support=to_support)
    with transaction.atomic():
        # Two requests of one person wait for each other here, so both rules below hold.
        # So does the deletion of the account, which takes the person out of their reports.
        sender = CustomUser.objects.select_for_update(no_key=True).get(pk=user.pk)
        if sender.is_deleted:
            raise NotFound
        mine = ContentReport.objects.filter(reporter_id=user.pk)
        existing = mine.filter(
            kind=found.kind, item_key=found.key, status=ReportStatus.OPEN
        ).first()
        if existing is not None:
            existing = mine.select_for_update().get(pk=existing.pk)
            if existing.status == ReportStatus.OPEN:
                if "question" in found.copy:
                    _add_question(existing, found.copy["question"])
                if _is_for_support(reason) and not _is_for_support(existing.reason):
                    _take_reason(existing, user, reason, note)
                elif audience == ReportAudience.SUPPORT and not goes_to_support(existing):
                    pass_on(existing, by=user, why="reporter")
                return existing, False
        since = timezone.now() - timedelta(days=1)
        if mine.filter(created_at__gte=since).count() >= REPORTS_PER_DAY:
            raise Refused(
                f"You can send {REPORTS_PER_DAY} reports a day. Try again tomorrow.",
                status=429,
                code="report_limit",
            )
        report = ContentReport.objects.create(
            team_id=found.team_id,
            reporter=user,
            reported_user_id=found.author_id,
            kind=found.kind,
            item_key=found.key,
            reason=reason,
            audience=audience,
        )
        ContentReportText.objects.create(
            report=report, note=note, item_copy=json.dumps(found.copy, ensure_ascii=False)
        )
        _log(SecurityAction.REPORT_SENT, user, report)
        if audience == ReportAudience.TEAM:
            report_notices.ask_managers(report, team_manager_ids(report.team_id))
        else:
            _signal_support(report)
    return report, True


def alert_key(report_id) -> str:
    """The `OpsAlert` that mails Genos support about this report (`report_handover`)."""
    return f"report:{report_id}"


def pass_on(report: ContentReport, *, by, why: str, now: datetime | None = None) -> None:
    """A report for the team goes to Genos support as well. The team can still answer it. `by` is
    None for the scheduled hand-over (`report_handover`). `report` is locked and open."""
    report.escalated_at = now or timezone.now()
    report.save(update_fields=["escalated_at"])
    _log(SecurityAction.REPORT_SENT, by, report, passed_on="support", why=why)
    _signal_support(report)


def _take_reason(report: ContentReport, user, reason: str, note: str) -> None:
    """The reporter says now that this open report is about something only support answers."""
    report.reason = reason
    report.audience = ReportAudience.SUPPORT
    report.save(update_fields=["reason", "audience"])
    if note:
        words = report.text
        words.note = "\n\n".join(filter(None, (words.note, note)))
        words.save(update_fields=["note"])
    _log(SecurityAction.REPORT_SENT, user, report, passed_on="support", why="reason")
    report_notices.sync_requests(report, ())
    _signal_support(report)


def _log(action: str, user, report: ContentReport, **metadata: str) -> None:
    """No team on the row: the team's own log must not say that there is a report."""
    record_security_event(
        action,
        actor=user,
        target_type="content_report",
        target_id=report.pk,
        metadata=metadata,
    )


# ── answer ───────────────────────────────────────────────────────────────────────────────────────


def get_report(user, report_id) -> ContentReport:
    report = (
        readable_reports(user)
        .select_related("text", "team", "reporter", "reported_user", "answered_by")
        .filter(pk=report_id)
        .first()
    )
    if report is None:
        raise NotFound
    return report


def answer(user, report_id, outcome: Any) -> ContentReport:
    """Close an open report. The first answer stands."""
    with transaction.atomic():
        report = readable_reports(user).select_for_update(of=("self",)).filter(pk=report_id).first()
        if report is None:
            raise NotFound
        if outcome not in ANSWERS:
            raise Refused(f"`outcome` must be one of: {', '.join(ANSWERS)}.")
        _must_be_open(report)
        _close(user, report, outcome)
    return get_report(user, report_id)


def delete_item(user, report_id, *, tell_author: Any = True) -> ContentReport:
    """Delete the reported item and close the report, both or neither.

    The right to delete is this report: it must be open and `user` must be allowed to answer it,
    and only the item it names is deleted (`reported_item_delete`), also in a chat, task or note
    that `user` cannot open. An item that is gone already closes the report the same way.

    The author is told what was deleted, why, and where to object, unless `tell_author` is False:
    the choice of the person who answers, for when it would put somebody at risk. Nobody is told
    when our own records do not say who the author is.

    Other open reports of the same item are answered with it when `user` may answer them; one that
    only Genos support may answer stays open for support."""
    if not isinstance(tell_author, bool):
        raise Refused("`tellAuthor` must be true or false.")
    with transaction.atomic():
        found = readable_reports(user).filter(pk=report_id).first()
        if found is None:
            raise NotFound
        # In one order, so that two people answering two reports of one item cannot block each other.
        locked = {
            r.pk: r
            for r in readable_reports(user)
            .select_for_update(of=("self",))
            .filter(Q(pk=found.pk) | (same_item(found) & Q(status=ReportStatus.OPEN)))
            .order_by("pk")
        }
        report = locked.get(found.pk)
        if report is None:
            raise NotFound
        _must_be_open(report)
        # Support works for Genos, not in the team: the team's history does not name them.
        in_the_team = report.audience == ReportAudience.TEAM and user.pk in team_manager_ids(
            report.team_id
        )
        deleted = delete_reported_item(report, named=in_the_team)
        if not deleted:
            details = {"item": "already_gone"}
        elif report.reported_user_id is None:
            # Our records do not say who wrote it, such as an unconfirmed comment in a note.
            details = {"author": "not_known"}
        elif tell_author and report_notices.tell_author(report, by_support=not in_the_team):
            details = {"author": "told"}
        else:
            details = {"author": "not_told"}
        for each in locked.values():
            if each.status == ReportStatus.OPEN:
                _close(user, each, ReportOutcome.ITEM_DELETED, **details)
    return get_report(user, report_id)


def _must_be_open(report: ContentReport) -> None:
    if report.status != ReportStatus.OPEN:
        raise Refused("This report was already answered.", status=409, code="already_answered")


def _close(user, report: ContentReport, outcome: str, **metadata: str) -> None:
    """The one place a report is answered. `report` is locked and open."""
    report.status = ReportStatus.ANSWERED
    report.outcome = outcome
    report.answered_by = user
    report.answered_at = timezone.now()
    report.save(update_fields=["status", "outcome", "answered_by", "answered_at"])
    _log(SecurityAction.REPORT_ANSWERED, user, report, outcome=outcome, **metadata)
    report_notices.close_requests(report)
    # Nothing is left for support to do: what happens next is news again.
    transaction.on_commit(lambda: ops_alerts.resolve_alert(alert_key(report.pk)), robust=True)
    report_notices.tell_reporter(report)
