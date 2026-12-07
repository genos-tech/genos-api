"""Tell the owner by email when a passkey is added or removed (MIP-2980, plan Q5).

Same rules as `credential_alert` (MIP-2240): sent after the surrounding transaction commits, from
a background step, never raises, goes to the address the owner signed up with, is a security
notice (no switch, no email category), and never holds a secret. It names the passkey by the
label the owner sees, trimmed to one bounded line. Copy is in the app's seven languages; any
other language reads English. The non-English texts follow the wording of the credential
emails and are for a native-reader check.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from django.db import transaction

from apis.request_id import describe_exception
from origin.services import credential_alert
from origin.services.email import send_templated_email

logger = logging.getLogger(__name__)

ADDED = "added"
REMOVED = "removed"

_COPY: dict[str, dict] = {
    "en": {
        ADDED: {
            "subject": "A passkey was added to your Genos account",
            "heading": "A passkey was added",
            "body": 'A passkey named "{label}" was added on {when} (UTC).',
            "undo": (
                "If this wasn't you, remove it in Settings > Security and change your password."
            ),
        },
        REMOVED: {
            "subject": "A passkey was removed from your Genos account",
            "heading": "A passkey was removed",
            "body": 'The passkey named "{label}" was removed on {when} (UTC).',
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
            "body": "{when} (UTC) に、パスキー「{label}」が追加されました。",
            "undo": "心当たりがない場合は、設定 > セキュリティで削除し、パスワードを変更してください。",
        },
        REMOVED: {
            "subject": "Genos アカウントからパスキーが削除されました",
            "heading": "パスキーが削除されました",
            "body": "{when} (UTC) に、パスキー「{label}」が削除されました。",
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
            "body": "{when}（UTC），添加了名为“{label}”的通行密钥。",
            "undo": "如果不是您本人操作，请在“设置 > 安全”中删除它，并更改密码。",
        },
        REMOVED: {
            "subject": "您的 Genos 账户移除了一个通行密钥",
            "heading": "移除了一个通行密钥",
            "body": "{when}（UTC），名为“{label}”的通行密钥已被移除。",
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
            "body": 'El {when} (UTC) se añadió una llave de acceso llamada "{label}".',
            "undo": ("Si no fuiste tú, elimínala en Ajustes > Seguridad y cambia tu contraseña."),
        },
        REMOVED: {
            "subject": "Se eliminó una llave de acceso de tu cuenta de Genos",
            "heading": "Se eliminó una llave de acceso",
            "body": 'El {when} (UTC) se eliminó la llave de acceso llamada "{label}".',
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
            "body": "Une clé d'accès nommée « {label} » a été ajoutée le {when} (UTC).",
            "undo": (
                "Si ce n'était pas vous, supprimez-la dans Paramètres > Sécurité et changez votre "
                "mot de passe."
            ),
        },
        REMOVED: {
            "subject": "Une clé d'accès a été supprimée de votre compte Genos",
            "heading": "Une clé d'accès a été supprimée",
            "body": "La clé d'accès nommée « {label} » a été supprimée le {when} (UTC).",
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
            "body": '{when} (UTC) को "{label}" नाम की पासकी जोड़ी गई।',
            "undo": ("अगर यह आपने नहीं किया, तो सेटिंग > सुरक्षा में इसे हटाएँ और अपना पासवर्ड बदलें।"),
        },
        REMOVED: {
            "subject": "आपके Genos खाते से एक पासकी हटाई गई",
            "heading": "एक पासकी हटाई गई",
            "body": '{when} (UTC) को "{label}" नाम की पासकी हटाई गई।',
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
            "body": 'في {when} (UTC) تمت إضافة مفتاح المرور المسمّى "{label}".',
            "undo": ("إذا لم تكن أنت، فاحذفه من الإعدادات > الأمان وغيّر كلمة المرور."),
        },
        REMOVED: {
            "subject": "تمت إزالة مفتاح مرور من حسابك في Genos",
            "heading": "تمت إزالة مفتاح مرور",
            "body": 'في {when} (UTC) تمت إزالة مفتاح المرور المسمّى "{label}".',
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
    fields = {
        "name": user.username,
        "label": safe_label,
        "when": when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M"),
    }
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
