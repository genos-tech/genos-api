"""Tell the owner by email when an API key or an AI-app connection is paused automatically
(MIP-3021).

Same rules as `credential_alert` (MIP-2240): sent after the surrounding transaction commits, from
a background step, never raises, goes to the address the owner signed up with, is a security
notice (no switch, no email category), and never holds a secret or any part of a key.

The mail hangs off the `credential.suspended` security event (`security_events`), which is written
only when a credential really was paused (`credential_guard.suspend`: mode `enforce`, and only the
call that changed the row), so each pause is told once. It is in English and Japanese; the other
languages read English until their wording is reviewed. The layout is the paused-passkey one.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from django.conf import settings
from django.db import transaction

from apis.request_id import describe_exception
from origin.services import credential_alert
from origin.services.email import send_templated_email
from origin.services.mail_names import without_link

logger = logging.getLogger(__name__)

# The event's `target_type`.
API_KEY = "api_key"
CONNECTION = "mcp_connection"

# `suspended_reason` values with their own words (`credential_guard`); any other reads `_OTHER`.
_OTHER = "other"

_COPY: dict[str, dict] = {
    "en": {
        "greeting": "Hi {name},",
        "sign": "The Genos team",
        "link": "Open Settings > Developer",
        API_KEY: {
            "subject": "Your Genos API key was paused",
            "heading": "An API key was paused",
            "body": (
                'Genos paused your API key "{label}" on {when} (UTC). '
                "Anything that uses it stops working until you re-enable it."
            ),
        },
        CONNECTION: {
            "subject": "An AI app connected to your Genos account was paused",
            "heading": "A connected AI app was paused",
            "body": (
                'Genos paused the connected AI app "{label}" on {when} (UTC). '
                "It can't use Genos until you re-enable it."
            ),
        },
        "why": {
            "read_volume": "Why: it read an unusually large amount of data in a short time.",
            "forbidden_burst": "Why: many of its requests were refused in a short time.",
            _OTHER: "Why: a security check paused it.",
        },
        "todo": (
            'If you know why this happened, open Settings > Developer and choose "Re-enable" '
            "next to it. Genos may ask you to confirm your password. If you don't recognize "
            "this activity, revoke it there and change your password."
        ),
    },
    "ja": {
        "greeting": "{name} さん",
        "sign": "Genos チーム",
        "link": "設定 > Developer を開く",
        API_KEY: {
            "subject": "Genos の API キーが一時停止されました",
            "heading": "API キーの一時停止",
            "body": (
                "{when} (UTC) に、API キー「{label}」が一時停止されました。"
                "再有効化するまで、このキーを使う連携は動作しません。"
            ),
        },
        CONNECTION: {
            "subject": "Genos アカウントに接続した AI アプリが一時停止されました",
            "heading": "接続済み AI アプリの一時停止",
            "body": (
                "{when} (UTC) に、接続済みの AI アプリ「{label}」が一時停止されました。"
                "再有効化するまで、このアプリは Genos を利用できません。"
            ),
        },
        "why": {
            "read_volume": "理由: 短時間に、通常より非常に多くのデータが読み取られました。",
            "forbidden_burst": "理由: 短時間に、多くのリクエストが拒否されました。",
            _OTHER: "理由: セキュリティ上の確認により一時停止されました。",
        },
        "todo": (
            "原因に心当たりがある場合は、設定 > Developer を開き、該当の項目の「再有効化」を"
            "選んでください。パスワードの確認を求められることがあります。"
            "心当たりがない場合は、そこで取り消したうえで、パスワードを変更してください。"
        ),
    },
}

LOCALES = tuple(_COPY)


def build_message(user, *, kind: str, label: str, reason: str, when: datetime) -> dict:
    """The subject and template context in the owner's language. Pure: sends nothing."""
    locale = credential_alert._locale(user)
    if locale not in _COPY:
        locale = "en"
    copy = _COPY[locale]
    part = copy[kind]
    # One bounded line: a key is named by whoever made it, an app by itself.
    fields = {
        "name": user.username,
        "label": without_link(" ".join(str(label or "").split())[:80]),
        "when": when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M"),
    }
    return {
        "subject": part["subject"],
        "context": {
            "lang": locale,
            "dir": "ltr",
            "heading": part["heading"],
            "greeting": copy["greeting"].format(**fields),
            "body": part["body"].format(**fields),
            "items": [],
            "why": copy["why"].get(reason) or copy["why"][_OTHER],
            "todo": copy["todo"],
            "link_label": copy["link"],
            "link_url": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/workspace?settings=developer",
            "sign": copy["sign"],
        },
    }


def _paused_row(kind: str, row_id):
    """(owner, label) of the paused key or connection, or None."""
    if kind == API_KEY:
        from origin.models.common.api_key_models import ApiKey  # noqa: PLC0415

        key = ApiKey.objects.select_related("user").filter(pk=row_id).first()
        return (key.user, key.name) if key else None
    from origin.models.common.mcp_connection_models import McpConnection  # noqa: PLC0415

    row = McpConnection.objects.select_related("user", "application").filter(pk=row_id).first()
    return (row.user, row.application.name or row.application.client_id) if row else None


def _send(kind: str, row_id, *, reason: str, when: datetime) -> None:
    try:
        found = _paused_row(kind, row_id)
        if found is None:
            return
        user, label = found
        # GitHub accounts with no public address carry a placeholder one: nothing to send to.
        if not user.is_active or not user.email or user.email.endswith(".noemail.local"):
            return
        message = build_message(user, kind=kind, label=label, reason=reason, when=when)
        send_templated_email(
            to=user.email,
            subject=message["subject"],
            template_base="passkey_paused",
            context=message["context"],
        )
    except Exception as exc:  # noqa: BLE001 - a notice never undoes what it reports
        logger.error("Pause email failed kind=%s id=%s: %s", kind, row_id, describe_exception(exc))


def notify_paused(kind: str, row_id, *, reason: str) -> None:
    """Email the owner that this key or connection was paused, after the commit and from a
    background step. `kind` is `API_KEY` or `CONNECTION`. Never raises."""
    when = datetime.now(timezone.utc)
    try:
        if kind not in (API_KEY, CONNECTION):
            return
        transaction.on_commit(
            lambda: credential_alert._spawn(lambda: _send(kind, row_id, reason=reason, when=when)),
            robust=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Pause email failed kind=%s: %s", kind, describe_exception(exc))
