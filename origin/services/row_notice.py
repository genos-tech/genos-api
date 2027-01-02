"""The notice on a live event (MIP-4133): what this person is told, as `notice` decides it for the
push, so that the open app can show it without deciding it a second time.

A row of the Activity feed carries `notice` in its live event: the words, the link and the switch
that can silence it, or why there is nothing to tell. An Inbox item has no live row, so its notice
goes to the person's open pages as a card, the way the Mac app gets its cards.

Off until NOTICE_ON_ROWS_ENABLED. No app reads either yet. What the app still asks itself: its own
switches, whether it is in use and whether the thing is on screen.
"""

from __future__ import annotations

import logging
import uuid

from django.conf import settings

from apis.request_id import describe_exception
from origin.models.common.notification_models import NotificationPreference
from origin.models.common.user_models import CustomUser
from origin.services import after_save, notice_titles, realtime_push
from origin.services.activity_minimal_card import (
    minimal_card_ids_failing_closed,
    notice_links_failing_open,
)
from origin.services.direct_chat_membership import openable_team_id
from origin.services.notice import (
    PUSH,
    Notice,
    Silence,
    activity_notice,
    inbox_notice,
    unannounced,
    under_place,
)
from origin.services.webpush_gating import activity_muted_by

logger = logging.getLogger(__name__)

#: In a card's `apps`: it is for the person's open pages, not for one Mac app. No device has this id.
EVERY_PAGE = "every-page"

#: Why a row of a job that announces nothing says nothing (`webpush_dispatch.no_push`).
QUIET = "the server announces this nowhere"


def add_to_rows(rows, wires, *, minimal: set | None = None) -> None:
    """Give each of `wires`, the serialised `rows` in the same order, its `notice`.

    `minimal`: the rows whose recipient cannot open the task, when the caller already asked.
    All rows get one or none does: rows of one send are written with their shared parts once
    (`activity_batch`). Never raises: a row without a notice is the row as it was."""
    if not settings.NOTICE_ON_ROWS_ENABLED or not wires:
        return
    try:
        notices = _of_rows([row for row in rows if row is not None], minimal)
        if len(notices) != len(wires):
            raise ValueError("as many notices as rows")
        for wire, notice in zip(wires, notices):
            wire["notice"] = notice
    except Exception as exc:  # noqa: BLE001 - the row is the news; the notice only words it
        logger.warning("row notices could not be made: %s", describe_exception(exc))


def _of_rows(rows, minimal: set | None) -> list[dict]:
    # Asked for all rows at once: a message to a group files one row per member.
    if minimal is None:
        minimal = minimal_card_ids_failing_closed(rows)
    links = notice_links_failing_open(rows, skip=minimal)
    prefs = {
        str(row.user_id): row
        for row in NotificationPreference.objects.filter(
            user_id__in={act.recipient_id for act in rows}
        )
    }

    def is_muted(act, category):
        return activity_muted_by(prefs.get(str(act.recipient_id)), act, category)

    told = [
        Silence(QUIET)
        if (act.meta or {}).get("quiet")
        else unannounced(act)
        or activity_notice(
            act,
            PUSH,
            minimal=act.id in minimal,
            task_link=links.get(act.id),
            is_muted=is_muted,
        )
        for act in rows
    ]
    languages = _languages_of(
        act.recipient_id for act, notice in zip(rows, told) if _has_our_words(notice)
    )
    return [_wire(notice, languages.get(str(act.recipient_id))) for act, notice in zip(rows, told)]


def _has_our_words(notice) -> bool:
    """Whether the server says part of it itself, so in the reader's language."""
    return isinstance(notice, Notice) and (
        notice_titles.translatable(notice.title) or notice_titles.translatable(notice.body)
    )


def _languages_of(user_ids) -> dict[str, str]:
    ids = set(user_ids)
    if not ids:
        return {}
    found = CustomUser.objects.filter(pk__in=ids).values_list("pk", "language")
    return {str(pk): language for pk, language in found}


def _wire(notice: Notice | Silence, language: str | None) -> dict:
    """As a browser card shows it (`webpush_dispatch._queue_push`)."""
    if isinstance(notice, Silence):
        return {"silent": notice.reason}
    body = notice_titles.in_language(notice.body, language)
    return {
        "title": notice_titles.in_language(notice.title, language),
        "body": under_place(notice.card_place, body),
        "url": notice.url,
        "category": notice.category,
        **({"switch": notice.switch} if notice.switch else {}),
        **({"appFamily": notice.app_family} if notice.app_family else {}),
    }


def send_inbox_card(item, *, title: str | None, body: str) -> None:
    """The notice of an Inbox item, to the receiver's open pages. Sent on the live lane, so a slow
    sockets service delays no push. Never raises."""
    if not settings.NOTICE_ON_ROWS_ENABLED:
        return
    try:
        from origin.services.webpush_dispatch import _avatar_url  # noqa: PLC0415 - it imports this

        notice = inbox_notice(item, PUSH, title=title, body=body)
        if isinstance(notice, Silence):
            return
        language = None
        if _has_our_words(notice):
            language = _languages_of([item.receiver_id]).get(str(item.receiver_id))
        url = notice.url
        item_team = getattr(item, "team_id", None)
        if item_team and (team_id := openable_team_id(item.receiver_id, item_team)):
            url += f"{'&' if '?' in url else '?'}team={team_id}"
        after_save.submit(
            after_save.LIVE,
            f"user:{item.receiver_id}",
            realtime_push.send_app_card,
            item.receiver_id,
            {
                "id": uuid.uuid4().hex,
                "apps": [EVERY_PAGE],
                "tag": f"inbox:{item.item_id}",
                "title": notice_titles.in_language(notice.title, language),
                "body": notice_titles.in_language(notice.body, language),
                "url": url,
                "icon": _avatar_url(getattr(item, "sender", None)),
                "messageId": None,
            },
        )
    except Exception as exc:  # noqa: BLE001 - the item is filed and the push still goes
        logger.warning(
            "inbox notice card failed item=%s: %s",
            getattr(item, "item_id", "?"),
            describe_exception(exc),
        )
