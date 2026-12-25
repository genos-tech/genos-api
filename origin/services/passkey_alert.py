"""Tell the owner by email when a passkey is added, removed (MIP-2980, plan Q5) or paused
(MIP-3019).

Same rules as `credential_alert` (MIP-2240): sent after the surrounding transaction commits, from
a background step, never raises, goes to the address the owner signed up with, is a security
notice (no switch, no email category), and never holds a secret. It names the passkey by the
label the owner sees, trimmed to one bounded line. Copy is in the app's seven languages; any
other language reads English. The non-English texts follow the wording of the credential
emails and are for a native-reader check.

The "paused" mail hangs off the `passkey.suspended` security event (`security_events`), so any
code that pauses a passkey and records the event sends it. It is in English and Japanese; the
other languages read English until their wording is reviewed. It is sent only while
`PASSKEYS_ENABLED` is on. Each pause is told once: the first event of a burst names every
passkey of that person, paused for that reason, that has not been told yet, and the others of the
burst then find nothing left to say.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.db import transaction

from apis.request_id import describe_exception
from origin.services import credential_alert, passkeys, security_events
from origin.services.email import send_templated_email
from origin.services.user_time import stamp_for

logger = logging.getLogger(__name__)

ADDED = "added"
REMOVED = "removed"

_COPY: dict[str, dict] = {
    "en": {
        ADDED: {
            "subject": "A passkey was added to your Genos account",
            "heading": "A passkey was added",
            "body": 'A passkey named "{label}" was added on {when} ({zone}).',
            "undo": (
                "If this wasn't you, remove it in Settings > Security and change your password."
            ),
        },
        REMOVED: {
            "subject": "A passkey was removed from your Genos account",
            "heading": "A passkey was removed",
            "body": 'The passkey named "{label}" was removed on {when} ({zone}).',
            "undo": ("If this wasn't you, check Settings > Security and change your password."),
        },
        "greeting": "Hi {name},",
        "ok": "If this was you, there is nothing to do.",
        "sign": "The Genos team",
    },
    "ja": {
        ADDED: {
            "subject": "Genos アカウントにパスキーが追加されました",
            "heading": "パスキーが追加されました",
            "body": "{when} ({zone}) に、パスキー「{label}」が追加されました。",
            "undo": "心当たりがない場合は、設定 > セキュリティで削除し、パスワードを変更してください。",
        },
        REMOVED: {
            "subject": "Genos アカウントからパスキーが削除されました",
            "heading": "パスキーが削除されました",
            "body": "{when} ({zone}) に、パスキー「{label}」が削除されました。",
            "undo": "心当たりがない場合は、設定 > セキュリティを確認し、パスワードを変更してください。",
        },
        "greeting": "{name} さん",
        "ok": "ご自身の操作であれば、何もする必要はありません。",
        "sign": "Genos チーム",
    },
    "zh": {
        ADDED: {
            "subject": "您的 Genos 账户新增了一个通行密钥",
            "heading": "新增了一个通行密钥",
            "body": "{when}（{zone}），添加了名为“{label}”的通行密钥。",
            "undo": "如果不是您本人操作，请在“设置 > 安全”中删除它，并更改密码。",
        },
        REMOVED: {
            "subject": "您的 Genos 账户移除了一个通行密钥",
            "heading": "移除了一个通行密钥",
            "body": "{when}（{zone}），名为“{label}”的通行密钥已被移除。",
            "undo": "如果不是您本人操作，请检查“设置 > 安全”，并更改密码。",
        },
        "greeting": "{name}，您好：",
        "ok": "如果是您本人操作，无需处理。",
        "sign": "Genos 团队",
    },
    "es": {
        ADDED: {
            "subject": "Se añadió una llave de acceso a tu cuenta de Genos",
            "heading": "Se añadió una llave de acceso",
            "body": 'El {when} ({zone}) se añadió una llave de acceso llamada "{label}".',
            "undo": ("Si no fuiste tú, elimínala en Ajustes > Seguridad y cambia tu contraseña."),
        },
        REMOVED: {
            "subject": "Se eliminó una llave de acceso de tu cuenta de Genos",
            "heading": "Se eliminó una llave de acceso",
            "body": 'El {when} ({zone}) se eliminó la llave de acceso llamada "{label}".',
            "undo": "Si no fuiste tú, revisa Ajustes > Seguridad y cambia tu contraseña.",
        },
        "greeting": "Hola, {name}:",
        "ok": "Si fuiste tú, no tienes que hacer nada.",
        "sign": "El equipo de Genos",
    },
    "fr": {
        ADDED: {
            "subject": "Une clé d'accès a été ajoutée à votre compte Genos",
            "heading": "Une clé d'accès a été ajoutée",
            "body": "Une clé d'accès nommée « {label} » a été ajoutée le {when} ({zone}).",
            "undo": (
                "Si ce n'était pas vous, supprimez-la dans Paramètres > Sécurité et changez votre "
                "mot de passe."
            ),
        },
        REMOVED: {
            "subject": "Une clé d'accès a été supprimée de votre compte Genos",
            "heading": "Une clé d'accès a été supprimée",
            "body": "La clé d'accès nommée « {label} » a été supprimée le {when} ({zone}).",
            "undo": (
                "Si ce n'était pas vous, vérifiez Paramètres > Sécurité et changez votre mot de passe."
            ),
        },
        "greeting": "Bonjour {name},",
        "ok": "Si c'était vous, il n'y a rien à faire.",
        "sign": "L'équipe Genos",
    },
    "hi": {
        ADDED: {
            "subject": "आपके Genos खाते में एक पासकी जोड़ी गई",
            "heading": "एक पासकी जोड़ी गई",
            "body": '{when} ({zone}) को "{label}" नाम की पासकी जोड़ी गई।',
            "undo": ("अगर यह आपने नहीं किया, तो सेटिंग > सुरक्षा में इसे हटाएँ और अपना पासवर्ड बदलें।"),
        },
        REMOVED: {
            "subject": "आपके Genos खाते से एक पासकी हटाई गई",
            "heading": "एक पासकी हटाई गई",
            "body": '{when} ({zone}) को "{label}" नाम की पासकी हटाई गई।',
            "undo": "अगर यह आपने नहीं किया, तो सेटिंग > सुरक्षा देखें और अपना पासवर्ड बदलें।",
        },
        "greeting": "नमस्ते {name},",
        "ok": "अगर यह आपने किया है, तो कुछ करने की ज़रूरत नहीं है।",
        "sign": "Genos टीम",
    },
    "ar": {
        ADDED: {
            "subject": "تمت إضافة مفتاح مرور إلى حسابك في Genos",
            "heading": "تمت إضافة مفتاح مرور",
            "body": 'في {when} ({zone}) تمت إضافة مفتاح المرور المسمّى "{label}".',
            "undo": ("إذا لم تكن أنت، فاحذفه من الإعدادات > الأمان وغيّر كلمة المرور."),
        },
        REMOVED: {
            "subject": "تمت إزالة مفتاح مرور من حسابك في Genos",
            "heading": "تمت إزالة مفتاح مرور",
            "body": 'في {when} ({zone}) تمت إزالة مفتاح المرور المسمّى "{label}".',
            "undo": "إذا لم تكن أنت، فراجع الإعدادات > الأمان وغيّر كلمة المرور.",
        },
        "greeting": "مرحبًا {name}،",
        "ok": "إذا كنت أنت من فعل ذلك، فلا حاجة لأي إجراء.",
        "sign": "فريق Genos",
    },
}

LOCALES = tuple(_COPY)


def build_message(user, *, event: str, label: str, when: datetime) -> dict:
    """The subject and template context in the owner's language. Pure: sends nothing."""
    locale = credential_alert._locale(user)
    if locale not in _COPY:
        locale = "en"
    copy = _COPY[locale]
    part = copy[event]
    # One bounded line: the label is typed by the member (or whoever holds the session).
    safe_label = " ".join(str(label or "").split())[:80]
    stamp, zone = stamp_for(user, when)
    fields = {"name": user.username, "label": safe_label, "when": stamp, "zone": zone}
    return {
        "subject": part["subject"],
        "context": {
            "lang": locale,
            "dir": "rtl" if locale in credential_alert._RTL else "ltr",
            "heading": part["heading"],
            "greeting": copy["greeting"].format(**fields),
            "body": part["body"].format(**fields),
            "ok": copy["ok"],
            "undo": part["undo"],
            "sign": copy["sign"],
        },
    }


def _send(user_pk, *, event: str, label: str, when: datetime) -> None:
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    try:
        user = CustomUser.objects.filter(pk=user_pk, is_active=True).first()
        # GitHub accounts with no public address carry a placeholder one: nothing to send to.
        if user is None or not user.email or user.email.endswith(".noemail.local"):
            return
        message = build_message(user, event=event, label=label, when=when)
        send_templated_email(
            to=user.email,
            subject=message["subject"],
            template_base="credential_created",
            context=message["context"],
        )
    except Exception as exc:  # noqa: BLE001 - a notice never undoes what it reports
        logger.error(
            "Passkey email failed event=%s user=%s: %s", event, user_pk, describe_exception(exc)
        )


def notify(user, *, event: str, label: str) -> None:
    """Send the owner email after the commit, from a background step. `event` is ADDED or REMOVED."""
    if event not in (ADDED, REMOVED):
        raise ValueError(event)
    when = datetime.now(timezone.utc)
    pk = user.pk
    transaction.on_commit(
        lambda: credential_alert._spawn(lambda: _send(pk, event=event, label=label, when=when)),
        robust=True,
    )


# ── Paused (MIP-3019) ───────────────────────────────────────────────────

# How far back a burst is gathered, and how long a told pause is remembered.
PAUSE_WINDOW_SECONDS = 3600

# `UserPasskey.suspended_reason` values with their own words; any other reads `_PAUSE_OTHER`.
REASON_COUNTER = "counter"  # the signature counter went backwards
REASON_RESET_REVIEW = "reset_review"  # added shortly before a password reset
_PAUSE_OTHER = "other"

# `one` / `many`: how many passkeys the mail names.
_PAUSED: dict[str, dict] = {
    "en": {
        "greeting": "Hi {name},",
        "sign": "The Genos team",
        "link": "Open Settings > Security",
        "item": '"{label}"',
        "one": {
            "subject": "A passkey on your Genos account was paused",
            "heading": "A passkey was paused",
            "body": (
                'Your passkey "{label}" was paused on {when} ({zone}). '
                "You can't sign in with it while it is paused."
            ),
            REASON_COUNTER: (
                "Why: Genos saw a sign that this passkey may have been copied.",
                "To use a passkey on that device again, open Settings > Security, remove the "
                "paused passkey and add it again. If you see activity you don't recognize, "
                "change your password.",
            ),
            REASON_RESET_REVIEW: (
                "Why: your password was reset, and this passkey was added shortly before that.",
                'If you added it, open Settings > Security, choose "Confirm" on the passkey and '
                "enter your new password to turn it back on. If you didn't add it, remove it.",
            ),
            _PAUSE_OTHER: (
                "Why: a security check paused it.",
                "Open Settings > Security to check it.",
            ),
        },
        "many": {
            "subject": "Passkeys on your Genos account were paused",
            "heading": "Passkeys were paused",
            "body": (
                "These passkeys were paused on {when} ({zone}). "
                "You can't sign in with them while they are paused."
            ),
            REASON_COUNTER: (
                "Why: Genos saw a sign that these passkeys may have been copied.",
                "To use passkeys on those devices again, open Settings > Security, remove the "
                "paused passkeys and add them again. If you see activity you don't recognize, "
                "change your password.",
            ),
            REASON_RESET_REVIEW: (
                "Why: your password was reset, and these passkeys were added shortly before that.",
                'For each one you added, open Settings > Security, choose "Confirm" on the '
                "passkey and enter your new password to turn it back on. Remove any you didn't "
                "add.",
            ),
            _PAUSE_OTHER: (
                "Why: a security check paused them.",
                "Open Settings > Security to check them.",
            ),
        },
    },
    "ja": {
        "greeting": "{name} さん",
        "sign": "Genos チーム",
        "link": "設定 > セキュリティを開く",
        "item": "「{label}」",
        "one": {
            "subject": "Genos アカウントのパスキーが一時停止されました",
            "heading": "パスキーの一時停止",
            "body": (
                "{when} ({zone}) に、パスキー「{label}」が一時停止されました。"
                "停止中は、このパスキーでサインインできません。"
            ),
            REASON_COUNTER: (
                "理由: このパスキーがコピーされた可能性を示す兆候が検出されました。",
                "その端末で再びパスキーを使うには、設定 > セキュリティで一時停止中のパスキーを削除し、"
                "追加し直してください。心当たりのない操作がある場合は、パスワードを変更してください。",
            ),
            REASON_RESET_REVIEW: (
                "理由: パスワードがリセットされました。このパスキーはその少し前に追加されたものです。",
                "ご自身で追加した場合は、設定 > セキュリティでこのパスキーの「確認」を選び、"
                "新しいパスワードを入力すると、再び使えるようになります。"
                "追加した覚えがない場合は、削除してください。",
            ),
            _PAUSE_OTHER: (
                "理由: セキュリティ上の確認により一時停止されました。",
                "設定 > セキュリティで確認してください。",
            ),
        },
        "many": {
            "subject": "Genos アカウントのパスキーが一時停止されました",
            "heading": "パスキーの一時停止",
            "body": (
                "{when} ({zone}) に、次のパスキーが一時停止されました。"
                "停止中は、これらのパスキーでサインインできません。"
            ),
            REASON_COUNTER: (
                "理由: これらのパスキーがコピーされた可能性を示す兆候が検出されました。",
                "それぞれの端末で再びパスキーを使うには、設定 > セキュリティで一時停止中のパスキーを削除し、"
                "追加し直してください。心当たりのない操作がある場合は、パスワードを変更してください。",
            ),
            REASON_RESET_REVIEW: (
                "理由: パスワードがリセットされました。これらのパスキーはその少し前に追加されたものです。",
                "ご自身で追加したパスキーは、設定 > セキュリティで「確認」を選び、"
                "新しいパスワードを入力すると、再び使えるようになります。"
                "追加した覚えがないものは削除してください。",
            ),
            _PAUSE_OTHER: (
                "理由: セキュリティ上の確認により一時停止されました。",
                "設定 > セキュリティで確認してください。",
            ),
        },
    },
}

PAUSED_LOCALES = tuple(_PAUSED)


def build_paused_message(user, *, labels: list[str], reason: str, when: datetime) -> dict:
    """The subject and template context for a pause. Pure: sends nothing."""
    locale = credential_alert._locale(user)
    if locale not in _PAUSED:
        locale = "en"
    copy = _PAUSED[locale]
    safe = [" ".join(str(label or "").split())[:80] for label in labels]
    part = copy["one" if len(safe) == 1 else "many"]
    why, todo = part.get(reason) or part[_PAUSE_OTHER]
    stamp, zone = stamp_for(user, when)
    fields = {"name": user.username, "label": safe[0], "when": stamp, "zone": zone}
    return {
        "subject": part["subject"],
        "context": {
            "lang": locale,
            "dir": "ltr",
            "heading": part["heading"],
            "greeting": copy["greeting"].format(**fields),
            "body": part["body"].format(**fields),
            "items": [copy["item"].format(label=label) for label in safe] if len(safe) > 1 else [],
            "why": why,
            "todo": todo,
            "link_label": copy["link"],
            "link_url": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/workspace?settings=security",
            "sign": copy["sign"],
        },
    }


def _send_paused(user_pk, *, labels: list[str], reason: str, when: datetime) -> None:
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    try:
        user = CustomUser.objects.filter(pk=user_pk, is_active=True).first()
        if user is None or not user.email or user.email.endswith(".noemail.local"):
            return
        message = build_paused_message(user, labels=labels, reason=reason, when=when)
        send_templated_email(
            to=user.email,
            subject=message["subject"],
            template_base="passkey_paused",
            context=message["context"],
        )
    except Exception as exc:  # noqa: BLE001 - a notice never undoes what it reports
        logger.error(
            "Passkey email failed event=paused user=%s: %s", user_pk, describe_exception(exc)
        )


def _untold(passkey_id) -> tuple | None:
    """(user pk, reason, [(label, suspended_at)]) of the pauses this event has to tell, or None.

    Takes each pause it returns, so no later event tells it again. With the cache down nothing can
    be taken and every event of a burst tells all of it: too many beats none."""
    from origin.models.common.passkey_models import UserPasskey  # noqa: PLC0415

    row = (
        UserPasskey.objects.filter(pk=passkey_id, suspended_at__isnull=False)
        .values_list("user_id", "suspended_reason")
        .first()
    )
    if row is None:
        return None
    user_pk, reason = row
    since = datetime.now(timezone.utc) - timedelta(seconds=PAUSE_WINDOW_SECONDS)
    recent = (
        UserPasskey.objects.filter(
            user_id=user_pk, suspended_reason=reason, suspended_at__gte=since
        )
        .order_by("suspended_at", "ts_created_at")
        .values_list("id", "label", "suspended_at")
    )
    mine = [
        (label, at)
        for pk, label, at in recent
        if security_events._first_in_window(
            f"passkeypausedmail:{pk}:{at.timestamp()}", PAUSE_WINDOW_SECONDS
        )
    ]
    return (user_pk, reason, mine) if mine else None


def notify_paused(passkey_id) -> None:
    """Email the owner of `passkey_id` that it was paused, after the commit and from a background
    step. Called for every `passkey.suspended` event that says `paused`. Never raises."""

    def after_commit() -> None:
        # Read after the commit, so a pause that is rolled back sends nothing and is not taken.
        found = _untold(passkey_id)
        if found is None:
            return
        user_pk, reason, rows = found
        labels = [label for label, _ in rows]
        credential_alert._spawn(
            lambda: _send_paused(user_pk, labels=labels, reason=reason, when=rows[0][1])
        )

    try:
        if passkeys.enabled():
            transaction.on_commit(after_commit, robust=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("Passkey email failed event=paused: %s", describe_exception(exc))
