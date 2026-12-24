"""What a report puts in an Inbox (MIP-3629).

* THE REQUEST, for each owner and editor of the team who may answer it (`ask_managers`): one row of
  type 11 that names nobody and quotes nothing. The app reads the rest from `GET /api/v3/reports/`,
  which checks again who may read it. Whoever answers first closes the request for all of them
  (`close_requests`).
* THE RESULT, for the person who reported (`tell_reporter`): a notice of type 0.

Both also go out as push and email, so neither says who reported, who was reported, or a word of
the item. Neither has a sender: a row's sender is shown, and a block hides what it sends.

The reported person gets nothing here, whatever their role.
"""

from __future__ import annotations

from collections.abc import Iterable

from origin.models.common.content_report_models import (
    ContentReport,
    ReportKind,
    ReportOutcome,
)
from origin.models.common.inbox_models import ITEM_TYPE_CONTENT_REPORT, InboxItems
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services.inbox_rows import update_inbox_rows
from origin.views.utils.scope_guards import is_guest, is_team_member, team_ids_for_user

# `item_optionals["kind"]`, by which a client tells the rows apart.
REQUEST_KIND = "content_report"
RESULT_KIND = "content_report_result"

_NOTICE = 0
# `request_status` of a request taken back; the row is deleted as well, so no app shows it.
_WITHDRAWN = "withdrawn"

# English and Japanese; every other language reads the English one.
_ITEMS = {
    "en": {
        ReportKind.MESSAGE: "a message",
        ReportKind.TASK_COMMENT: "a comment",
        ReportKind.TASK_BODY_COMMENT: "a comment",
        ReportKind.NOTE: "a note",
        ReportKind.NOTE_COMMENT: "a comment",
        ReportKind.PERSON: "a person",
        ReportKind.ASSISTANT_ANSWER: "an answer from Genos",
    },
    "ja": {
        ReportKind.MESSAGE: "メッセージ",
        ReportKind.TASK_COMMENT: "コメント",
        ReportKind.TASK_BODY_COMMENT: "コメント",
        ReportKind.NOTE: "ノート",
        ReportKind.NOTE_COMMENT: "コメント",
        ReportKind.PERSON: "ユーザー",
        ReportKind.ASSISTANT_ANSWER: "Genos の回答",
    },
}
_REQUEST = {
    "en": (
        "Somebody reported {item}",
        "Please look at it within 24 hours. After that, Genos support looks at it too.",
    ),
    "ja": (
        "{item}が報告されました",
        "24時間以内に確認してください。それを過ぎると、Genos サポートも確認します。",
    ),
}
_RESULT_TITLE = {
    "en": "Your report of {item} was answered",
    "ja": "{item}の報告に回答がありました",
}
_RESULT = {
    "en": {
        ReportOutcome.KEPT: "It was looked at, and nothing had to change.",
        ReportOutcome.HANDLED: "It was looked at, and something was done about it.",
        ReportOutcome.ITEM_DELETED: "What you reported was deleted.",
    },
    "ja": {
        ReportOutcome.KEPT: "確認の結果、変更の必要はありませんでした。",
        ReportOutcome.HANDLED: "確認し、対応しました。",
        ReportOutcome.ITEM_DELETED: "報告された内容は削除されました。",
    },
}


def language_of(user) -> str:
    language = (user.language or "").strip().lower().split("-")[0]
    return language if language in _ITEMS else "en"


def paragraph(text: str, *, bold: bool = False) -> dict:
    return {
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": [{"type": "text", "text": text, "styles": {"bold": True} if bold else {}}],
        "children": [],
    }


def write_row(*, receiver, team_id, title: str, lines: Iterable[str], **fields) -> InboxItems:
    """One Inbox row from Genos, with its push and email after the commit."""
    # Imported here, as in `request_notices`: the push dispatcher reaches back to the services.
    from origin.services.webpush_dispatch import schedule_push_for_inbox_item

    item = InboxItems.objects.create(
        team_id=team_id,
        sender=None,
        receiver=receiver,
        item_body=[paragraph(title, bold=True), *(paragraph(line) for line in lines)],
        **fields,
    )
    schedule_push_for_inbox_item(item, title=title)
    return item


def _requests(report: ContentReport):
    return InboxItems.objects.filter(
        team_id=report.team_id,
        item_type=ITEM_TYPE_CONTENT_REPORT,
        item_optionals__report_id=str(report.pk),
    )


def ask_managers(report: ContentReport, manager_ids: Iterable) -> int:
    """A request for each of these people who has none for this report yet; never for the reporter
    or the reported person. Returns how many were written."""
    wanted = set(manager_ids) - {report.reporter_id, report.reported_user_id}
    wanted -= set(_requests(report).values_list("receiver_id", flat=True))
    for receiver in CustomUser.objects.filter(pk__in=wanted, is_deleted=False).order_by("pk"):
        language = language_of(receiver)
        title, line = _REQUEST[language]
        write_row(
            receiver=receiver,
            team_id=report.team_id,
            title=title.format(item=_ITEMS[language][report.kind]),
            lines=[line],
            item_type=ITEM_TYPE_CONTENT_REPORT,
            item_optionals={"kind": REQUEST_KIND, "report_id": str(report.pk)},
            request_status="pending",
        )
    return len(wanted)


def sync_requests(report: ContentReport, manager_ids: Iterable) -> None:
    """The open requests follow who may answer today: a new owner or editor is asked, the request of
    somebody who is none any more leaves their Inbox, and is back when they are one again. One the
    person removed from their Inbox themselves stays removed.

    A new row is pushed and mailed only from a service that can do so. The `ops-alert-tick` cron
    cannot: there the row waits in the Inbox."""
    managers = set(manager_ids) - {report.reporter_id, report.reported_user_id}
    ask_managers(report, managers)
    rows = _requests(report)
    update_inbox_rows(
        rows.filter(request_status=_WITHDRAWN, receiver_id__in=managers),
        request_status="pending",
        is_deleted=False,
        is_read=False,
    )
    update_inbox_rows(
        rows.filter(request_status="pending", is_deleted=False).exclude(receiver_id__in=managers),
        request_status=_WITHDRAWN,
        is_deleted=True,
    )


def close_requests(report: ContentReport) -> None:
    """The report is answered: nobody has to answer it any more."""
    update_inbox_rows(
        _requests(report).filter(request_status="pending"),
        request_status="approved",
        is_read=True,
    )


def inbox_team(user, preferred):
    """The team whose Inbox `user` reads the notice in: `preferred` when they are in it, else a
    team they are in, else None. Never a closed one."""
    there = preferred and (is_team_member(preferred, user.pk) or is_guest(preferred, user.pk))
    wanted = [*([preferred] if there else []), *team_ids_for_user(user.pk)]
    live = set(
        TeamMaster.objects.filter(team_id__in=wanted, is_deleted=False).values_list(
            "team_id", flat=True
        )
    )
    return next((team_id for team_id in wanted if team_id in live), None)


def tell_reporter(report: ContentReport) -> None:
    """How the report ended. Not when they answered it themselves or their account is gone."""
    reporter = report.reporter
    if reporter is None or reporter.is_deleted or reporter.pk == report.answered_by_id:
        return
    team_id = inbox_team(reporter, report.team_id)
    if team_id is None:
        return
    language = language_of(reporter)
    write_row(
        receiver=reporter,
        team_id=team_id,
        title=_RESULT_TITLE[language].format(item=_ITEMS[language][report.kind]),
        lines=[_RESULT[language][report.outcome]],
        item_type=_NOTICE,
        item_optionals={
            "kind": RESULT_KIND,
            "report_id": str(report.pk),
            "outcome": report.outcome,
        },
        request_status="",
    )
