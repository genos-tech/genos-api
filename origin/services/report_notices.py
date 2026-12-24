"""What a report puts in an Inbox (MIP-3629).

* THE REQUEST, for each owner and editor of the team who may answer it (`ask_managers`): one row of
  type 11 that names nobody and quotes nothing. The app reads the rest from `GET /api/v3/reports/`,
  which checks again who may read it. Whoever answers first closes the request for all of them
  (`close_requests`).
* THE RESULT, for the person who reported (`tell_reporter`): a notice of type 0.
* THE DELETION, for the author of what was deleted (`tell_author`): a notice of type 0 with what it
  was, why, and how to object. It does not say that there was a report, so it has no report id
  either. It is the only thing the reported person ever gets. Only somebody our own records name as
  the author is told: of a comment inside a note or a task's text, only where genos-collab's record
  confirms who wrote it (MIP-3644); else only the document says so, and nobody is. Its time is part of the stored text, so it is in the author's time zone as it
  was when the item was deleted.

All of them go out as push and email too, with the title only, and no title says who reported, who
was reported, or a word of the item. None has a sender: a row's sender is shown, and a block hides
what it sends.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from origin.models.common.content_report_models import (
    ContentReport,
    ReportKind,
    ReportOutcome,
    ReportReason,
)
from origin.models.common.inbox_models import ITEM_TYPE_CONTENT_REPORT, InboxItems
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services.contact_form import support_address
from origin.services.inbox_rows import update_inbox_rows
from origin.services.user_time import is_valid_timezone
from origin.views.utils.scope_guards import is_guest, is_team_member, team_ids_for_user

# `item_optionals["kind"]`, by which a client tells the rows apart.
REQUEST_KIND = "content_report"
RESULT_KIND = "content_report_result"
DELETED_KIND = "content_deleted"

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
_DELETED = {
    "en": {
        "titles": {
            ReportKind.MESSAGE: "Your message was deleted",
            ReportKind.TASK_COMMENT: "Your comment was deleted",
            ReportKind.TASK_BODY_COMMENT: "Your comment was deleted",
            ReportKind.NOTE: "Your note was deleted",
            ReportKind.NOTE_COMMENT: "Your comment was deleted",
        },
        "named": "Its title was “{title}”.",
        "when": "You wrote it on {when}.",
        "when_team": "You wrote it on {when} in the team “{team}”.",
        "by_team": "The team's owner or an editor decided this.",
        "by_support": "Genos support decided this.",
        "why": "Why: {reason}",
        "object": "Do you think this is wrong? Write to {email}, and a person will look at it again.",
    },
    "ja": {
        "titles": {
            ReportKind.MESSAGE: "あなたのメッセージは削除されました",
            ReportKind.TASK_COMMENT: "あなたのコメントは削除されました",
            ReportKind.TASK_BODY_COMMENT: "あなたのコメントは削除されました",
            ReportKind.NOTE: "あなたのノートは削除されました",
            ReportKind.NOTE_COMMENT: "あなたのコメントは削除されました",
        },
        "named": "タイトル：「{title}」",
        "when": "{when}に書かれたものです。",
        "when_team": "{when}にチーム「{team}」で書かれたものです。",
        "by_team": "チームのオーナーまたは編集者が判断しました。",
        "by_support": "Genos サポートが判断しました。",
        "why": "理由：{reason}",
        "object": "この判断に異議がある場合は {email} までご連絡ください。担当者があらためて確認します。",
    },
}
_REASONS = {
    "en": {
        ReportReason.HARASSMENT: "harassment or bullying",
        ReportReason.HATE: "hate or threats",
        ReportReason.SEXUAL: "sexual content",
        ReportReason.SPAM: "spam or scam",
        ReportReason.PRIVATE_INFO: "somebody's private information",
        ReportReason.OTHER: "it breaks the rules for what people write in Genos",
    },
    "ja": {
        ReportReason.HARASSMENT: "嫌がらせ・いじめ",
        ReportReason.HATE: "ヘイト・脅迫",
        ReportReason.SEXUAL: "性的な内容",
        ReportReason.SPAM: "スパム・詐欺",
        ReportReason.PRIVATE_INFO: "他人の個人情報",
        ReportReason.OTHER: "Genos での投稿ルールへの違反",
    },
}
_MAX_TITLE = 120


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


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _written_at(copy: dict, author, language: str) -> str:
    """When the item was written, as its author's own app shows it: in the zone their browser
    reported (`timezone`), which is what stamps their messages, else the one they picked in their
    profile. With neither, UTC, and it says so."""
    zone = next(
        (z for z in (author.timezone, author.current_location) if is_valid_timezone(z)), None
    )
    try:
        when = datetime.fromisoformat(copy.get("sentAt") or "")
        local = when.astimezone(ZoneInfo(zone) if zone else UTC)
    except (TypeError, ValueError, OverflowError):
        # Not a time, or one no calendar here can show in that zone.
        return ""
    if language == "ja":
        stamp = f"{local:%Y/%m/%d %H:%M}"
        return stamp if zone else f"{stamp}（UTC）"
    stamp = (
        f"{_MONTHS[local.month - 1]} {local.day}, {local.year}, "
        f"{local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"
    )
    return stamp if zone else f"{stamp} UTC"


def tell_author(report: ContentReport, *, by_support: bool) -> bool:
    """The author of the item just deleted: what it was, why, and where to object. Whether they were
    told: not when the account is gone or in no team."""
    author = report.reported_user
    if author is None or author.is_deleted:
        return False
    team_id = inbox_team(author, report.team_id)
    if team_id is None:
        return False
    language = language_of(author)
    words = _DELETED[language]
    copy = json.loads(report.text.item_copy)
    lines = []
    title = " ".join(str(copy.get("title") or "").split())[:_MAX_TITLE]
    if title:
        lines.append(words["named"].format(title=title))
    if when := _written_at(copy, author, language):
        team = report.team
        lines.append(
            words["when_team"].format(when=when, team=team.team_name)
            if team
            else words["when"].format(when=when)
        )
    lines += [
        words["by_support" if by_support else "by_team"],
        words["why"].format(reason=_REASONS[language][report.reason]),
        words["object"].format(email=support_address()),
    ]
    write_row(
        receiver=author,
        team_id=team_id,
        title=words["titles"][report.kind],
        lines=lines,
        item_type=_NOTICE,
        item_optionals={
            "kind": DELETED_KIND,
            "item_kind": report.kind,
            "reason": report.reason,
        },
        request_status="",
    )
    return True
