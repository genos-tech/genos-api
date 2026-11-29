"""Tell the author of a skill when an operator or the system stops, hides or restores it (MIP-2192).

Before this the author found out only by opening the skill page: a held, hidden or taken-down skill
just stopped running for everybody else. Now each of the four events files ONE inbox item of type 0
(an activity notice; its body is BlockNote paragraphs, which the existing card renders, so no
frontend change) for the owner, in the skill's team, and goes through the existing push and email
path, so the person's own switches decide (`enable_inbox`, `email:inbox`, snooze). No new
notification category and no new screen.

THE PEOPLE WHO USED IT (MIP-2644). A takedown marked harmful also tells every account with an
install or a run-log row of the skill, once, with a fixed sentence: no operator reason (it was
written for the author) and nothing about a report.

PRIVACY. The notice says what happened and the sentence an operator or the check wrote for the
author (`moderation_reason`, which the author is shown on the skill page anyway). It never says who
reported the skill, how many did, or what they wrote: nothing about a reporter leaves the report row.

SAFE TO CALL INSIDE A TRANSACTION. The item is filed when the surrounding transaction commits, and a
failure here (a missing owner, the database) is logged with ids only and never undoes the decision
that caused it. Official skills (shipped by Genos) have no author to tell.
"""

from __future__ import annotations

import logging

from django.db import transaction

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.skills.skill_models import Skill, SkillInstall, SkillRunLog
from origin.services.skills import service

logger = logging.getLogger(__name__)

HELD = "held"
HIDDEN = "hidden"
TAKEN_DOWN = "taken_down"
RESTORED = "restored"
# Not events: the copy of a HELD notice whose hold is the first public version review (MIP-2665),
# and of the RESTORED notice that ends such a hold by listing the skill (MIP-2676).
FIRST_REVIEW = "first_review"
FIRST_LISTED = "first_listed"
EVENTS = (HELD, HIDDEN, TAKEN_DOWN, RESTORED)
# Not an author's event: what the people who installed or ran a harmful skill are told (MIP-2644).
REMOVED_HARMFUL = "removed_harmful"

# `item_optionals["kind"]`: what a client or a test reads to tell this item apart.
KIND = "skill_moderation"
ITEM_TYPE_NOTICE = 0
DEFAULT_LOCALE = "en"

# `title` is the push and email title and the card's first line; `what` says what happened, `next`
# what the author can do. `{slug}` is the skill's name as the author typed it (held to the slug rule),
# never its title. English and Japanese are the real pair; every other locale reads the English copy.
_COPY: dict[str, dict[str, dict[str, str]]] = {
    "en": {
        HELD: {
            "title": "Your skill /{slug} is waiting for a review",
            "what": "The automatic check flagged it, so only you can use it until an operator has looked.",
            "next": "Nothing is lost. You can keep editing it.",
        },
        FIRST_REVIEW: {
            "title": "Your skill /{slug} is waiting for a review",
            "what": "Thanks! New public skills get a short review before they're listed in "
            "Genos Hub. We'll list it once it's checked; nothing for you to do.",
            "next": "",
        },
        HIDDEN: {
            "title": "Your skill /{slug} was hidden after reports",
            "what": "Several people reported it, so it is hidden until an operator has looked.",
            "next": "Nothing is lost. You can keep editing it.",
        },
        TAKEN_DOWN: {
            "title": "Your skill /{slug} was taken down",
            "what": "An operator stopped it for everybody else. You can still read and edit it.",
            "next": "You cannot share it again until an operator restores it.",
        },
        FIRST_LISTED: {
            "title": "Your skill /{slug} is now listed in Genos Hub",
            "what": "",
            "next": "",
        },
        RESTORED: {
            "title": "Your skill /{slug} is back",
            "what": "An operator looked at it and put it back, so people can use it again.",
            "next": "",
        },
    },
    "ja": {
        HELD: {
            "title": "スキル /{slug} は確認待ちです",
            "what": "自動チェックで指摘があったため、運営が確認するまで利用できるのはあなただけです。",
            "next": "内容は失われません。編集は続けられます。",
        },
        FIRST_REVIEW: {
            "title": "スキル /{slug} は確認待ちです",
            "what": "ありがとうございます。新しい公開スキルは、Genos Hub に掲載する前に短い確認を行います。"
            "確認が済み次第掲載しますので、操作は必要ありません。",
            "next": "",
        },
        HIDDEN: {
            "title": "スキル /{slug} は報告により非表示になりました",
            "what": "複数の方から報告があったため、運営が確認するまで非表示になっています。",
            "next": "内容は失われません。編集は続けられます。",
        },
        TAKEN_DOWN: {
            "title": "スキル /{slug} は公開停止になりました",
            "what": "運営がほかの人への提供を止めました。あなたは引き続き読んで編集できます。",
            "next": "運営が復元するまで、再び共有することはできません。",
        },
        FIRST_LISTED: {
            "title": "スキル /{slug} が Genos Hub に掲載されました",
            "what": "",
            "next": "",
        },
        RESTORED: {
            "title": "スキル /{slug} が復元されました",
            "what": "運営が確認して元に戻したため、再び利用できます。",
            "next": "",
        },
    },
}
_USER_COPY: dict[str, dict[str, str]] = {
    "en": {
        "title": "The skill /{slug} was removed as harmful",
        "what": "You installed or ran this skill. Genos stopped it, and it can no longer be run.",
        "next": "Check what it created or changed for you. If you ran it in a connected AI app, "
        "also check what that app did during the run.",
    },
    "ja": {
        "title": "スキル /{slug} は有害と判断され、停止されました",
        "what": "あなたがインストールまたは実行したことのあるスキルです。Genos が停止したため、今後は実行できません。",
        "next": "このスキルがあなたのために作成・変更した内容を確認してください。接続した AI アプリで実行した場合は、"
        "そのアプリが実行中に行った操作も確認してください。",
    },
}
_REASON_LABEL = {"en": "Reason: ", "ja": "理由: "}


def locale_for(user) -> str:
    language = (getattr(user, "language", None) or "").strip().lower().split("-")[0]
    return language if language in _COPY else DEFAULT_LOCALE


def _paragraph(text: str, *, bold: bool = False) -> dict:
    return {
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": [{"type": "text", "text": text, "styles": {"bold": True} if bold else {}}],
        "children": [],
    }


def compose(
    skill: Skill, event: str, user, *, first_listing: bool = False
) -> tuple[str, list[dict]]:
    """`(title, item_body)` in the author's language. `first_listing`: the restore ended a first
    public version review, so the skill is listed now rather than "back"."""
    locale = locale_for(user)
    first_review = event == HELD and service.is_first_review_hold(skill)
    key = FIRST_REVIEW if first_review else event
    if event == RESTORED and first_listing:
        key = FIRST_LISTED
    copy = _COPY[locale][key]
    title = copy["title"].format(slug=skill.slug)
    body = [_paragraph(title, bold=True)]
    if copy["what"]:
        body.append(_paragraph(copy["what"]))
    reason = (skill.moderation_reason or "").strip()
    # The reason of a restore is the operator's note to the author; of a hold or a takedown, why.
    # The first-review sentence is already the body, in the author's language.
    if reason and not first_review and event in (HELD, TAKEN_DOWN, RESTORED):
        body.append(_paragraph(f"{_REASON_LABEL[locale]}{reason}"))
    if copy["next"]:
        body.append(_paragraph(copy["next"]))
    return title, body


def notify_author(skill: Skill, event: str, *, first_listing: bool = False) -> None:
    """File the notice for `skill`'s owner when the current transaction commits. Never raises."""
    if event not in EVENTS or skill.is_official or skill.owner_id is None:
        return
    skill_id, owner_id, team_id = skill.pk, skill.owner_id, skill.team_id

    def _file() -> None:
        try:
            _file_now(skill_id, owner_id, team_id, event, first_listing)
        except Exception:  # noqa: BLE001 - a notice never undoes a moderation decision
            logger.exception("skills: notice %s for skill=%s failed", event, skill_id)

    transaction.on_commit(_file)


def _file_now(skill_id, owner_id, team_id, event: str, first_listing: bool) -> None:
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415
    from origin.services.webpush_dispatch import schedule_push_for_inbox_item  # noqa: PLC0415

    skill = Skill.objects.filter(pk=skill_id).first()  # what is true now, not at the call
    owner = CustomUser.objects.filter(pk=owner_id, is_active=True, is_deleted=False).first()
    if skill is None or owner is None:
        return
    title, body = compose(skill, event, owner, first_listing=first_listing)
    item = InboxItems.objects.create(
        team_id=team_id,
        sender=None,  # system-authored
        receiver=owner,
        item_type=ITEM_TYPE_NOTICE,
        item_body=body,
        item_optionals={"kind": KIND, "event": event, "skill_id": str(skill_id)},
        request_status="",  # an activity, not a request
    )
    schedule_push_for_inbox_item(item, title=title)


def notify_users_of_harmful(skill: Skill) -> None:
    """File one notice for each account that installed or ran `skill` (its owner aside, who has
    their own), when the current transaction commits. Never raises."""
    skill_id, owner_id = skill.pk, skill.owner_id

    def _file() -> None:
        try:
            users = set(
                SkillInstall.objects.filter(skill_id=skill_id).values_list("user_id", flat=True)
            )
            users |= set(
                SkillRunLog.objects.filter(skill_id=skill_id).values_list("user_id", flat=True)
            )
            users.discard(owner_id)
        except Exception:  # noqa: BLE001 - a notice never undoes a moderation decision
            logger.exception("skills: users of harmful skill=%s could not be read", skill_id)
            return
        for user_id in users:
            try:
                _file_harmful_now(skill_id, user_id)
            except Exception:  # noqa: BLE001 - one person's failure does not stop the others
                logger.exception("skills: harmful notice for skill=%s failed", skill_id)
        logger.warning("skills: %d users told that %s is harmful", len(users), skill_id)

    transaction.on_commit(_file)


def _team_for(user, preferred):
    """The team whose inbox gets the notice (an inbox belongs to a team): the skill's own when the
    person is in it, else the first team they are in. A public skill's user need not share one."""
    owned = list(TeamMaster.objects.filter(owner=user).values_list("team_id", flat=True))
    joined = list(
        TeamMembers.objects.filter(attendee=user, is_deleted=False, team_id__isnull=False)
        .order_by("pk")
        .values_list("team_id", flat=True)
    )
    teams = joined + owned
    if preferred in teams:
        return preferred
    return teams[0] if teams else None


def _file_harmful_now(skill_id, user_id) -> None:
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415
    from origin.services.webpush_dispatch import schedule_push_for_inbox_item  # noqa: PLC0415

    skill = Skill.objects.filter(pk=skill_id).first()
    user = CustomUser.objects.filter(pk=user_id, is_active=True, is_deleted=False).first()
    if skill is None or user is None:
        return
    team_id = _team_for(user, skill.team_id)
    if team_id is None:
        return
    copy = _USER_COPY[locale_for(user)]
    title = copy["title"].format(slug=skill.slug)
    item = InboxItems.objects.create(
        team_id=team_id,
        sender=None,
        receiver=user,
        item_type=ITEM_TYPE_NOTICE,
        item_body=[
            _paragraph(title, bold=True),
            _paragraph(copy["what"]),
            _paragraph(copy["next"]),
        ],
        item_optionals={"kind": KIND, "event": REMOVED_HARMFUL, "skill_id": str(skill_id)},
        request_status="",
    )
    schedule_push_for_inbox_item(item, title=title)
