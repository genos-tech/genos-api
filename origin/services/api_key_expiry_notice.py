"""Tell a key's owner by email shortly before an API key expires (MIP-795).

A CI job or an AI app that uses a key stops working on the day it expires. This sends one email
per key, `WARN_DAYS` before, to the address the owner signed up with. Like the new-key notice
(`credential_alert`) it is an account notice, not a notification: it is not behind the email
categories. It names the key's label and its expiry date. It never holds a key, a hash or a token.

Run by the `notify_expiring_api_keys` cron. `expiry_notice_sent_at` makes it once per key: the row
is claimed before the send and released when the send fails, so a failure is retried on the next
run and two overlapping runs cannot both send. Copy is in the app's seven languages (the owner's
`language`); anything else reads English.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from apis.request_id import describe_exception
from origin.services.email import send_templated_email

logger = logging.getLogger(__name__)

# How long before the expiry the email goes out.
WARN_DAYS = 14

_RTL = {"ar"}

# `{label}` is the key's name, `{when}` its expiry date (UTC). en and ja are the reviewed wording;
# the others are drafts for Ken's wording OK.
_COPY: dict[str, dict] = {
    "en": {
        "subject": 'Your Genos API key "{label}" expires soon',
        "heading": "An API key is about to expire",
        "greeting": "Hi {name},",
        "body": (
            'Your API key "{label}" expires on {when} (UTC). After that, anything that uses it, '
            "such as a script or an AI app, stops working."
        ),
        "ok": "To keep it working, create a new key in Settings before then and switch to it.",
        "undo": "If you no longer use this key, you can ignore this message.",
        "sign": "The Genos team",
    },
    "ja": {
        "subject": "Genos の API キー「{label}」の有効期限がまもなく切れます",
        "heading": "API キーの有効期限が近づいています",
        "greeting": "{name} さん",
        "body": (
            "API キー「{label}」は {when} (UTC) に有効期限が切れます。期限が切れると、"
            "このキーを使っているスクリプトや AI アプリは動作しなくなります。"
        ),
        "ok": "引き続き使うには、それまでに設定で新しいキーを作成し、切り替えてください。",
        "undo": "このキーをもう使っていない場合は、このメールは無視してかまいません。",
        "sign": "Genos チーム",
    },
    "zh": {
        "subject": "您的 Genos API 密钥“{label}”即将到期",
        "heading": "API 密钥即将到期",
        "greeting": "{name}，您好：",
        "body": (
            "您的 API 密钥“{label}”将于 {when}（UTC）到期。到期后，使用它的脚本或 AI 应用将无法继续工作。"
        ),
        "ok": "如需继续使用，请在此之前于设置中创建新密钥并切换过去。",
        "undo": "如果您已不再使用此密钥，可以忽略这封邮件。",
        "sign": "Genos 团队",
    },
    "es": {
        "subject": 'Tu clave de API de Genos "{label}" caduca pronto',
        "heading": "Una clave de API está a punto de caducar",
        "greeting": "Hola, {name}:",
        "body": (
            'Tu clave de API "{label}" caduca el {when} (UTC). Después, lo que la use, como un '
            "script o una app de IA, dejará de funcionar."
        ),
        "ok": "Para que siga funcionando, crea una clave nueva en Ajustes antes de esa fecha y cámbiala.",
        "undo": "Si ya no usas esta clave, puedes ignorar este mensaje.",
        "sign": "El equipo de Genos",
    },
    "fr": {
        "subject": "Votre clé API Genos « {label} » expire bientôt",
        "heading": "Une clé API est sur le point d'expirer",
        "greeting": "Bonjour {name},",
        "body": (
            "Votre clé API « {label} » expire le {when} (UTC). Ensuite, tout ce qui l'utilise, "
            "comme un script ou une app IA, cessera de fonctionner."
        ),
        "ok": "Pour qu'elle continue de fonctionner, créez une nouvelle clé dans les Paramètres avant cette date et passez dessus.",
        "undo": "Si vous n'utilisez plus cette clé, vous pouvez ignorer ce message.",
        "sign": "L'équipe Genos",
    },
    "hi": {
        "subject": "आपकी Genos API कुंजी \"{label}\" जल्द समाप्त होगी",
        "heading": "एक API कुंजी समाप्त होने वाली है",
        "greeting": "नमस्ते {name},",
        "body": (
            "आपकी API कुंजी \"{label}\" {when} (UTC) को समाप्त हो जाएगी। इसके बाद इसका उपयोग करने वाली "
            "स्क्रिप्ट या AI ऐप काम करना बंद कर देंगे।"
        ),
        "ok": "इसे चालू रखने के लिए, उससे पहले सेटिंग्स में नई कुंजी बनाएँ और उस पर स्विच करें।",
        "undo": "अगर आप अब इस कुंजी का उपयोग नहीं करते, तो इस संदेश को अनदेखा कर सकते हैं।",
        "sign": "Genos टीम",
    },
    "ar": {
        "subject": 'ينتهي مفتاح API الخاص بك في Genos "{label}" قريبًا',
        "heading": "مفتاح API على وشك الانتهاء",
        "greeting": "مرحبًا {name}،",
        "body": (
            'ينتهي مفتاح API الخاص بك "{label}" في {when} (UTC). بعد ذلك سيتوقف كل ما يستخدمه، '
            "مثل نص برمجي أو تطبيق ذكاء اصطناعي، عن العمل."
        ),
        "ok": "لإبقائه يعمل، أنشئ مفتاحًا جديدًا في الإعدادات قبل ذلك الموعد وانتقل إليه.",
        "undo": "إذا لم تعد تستخدم هذا المفتاح، يمكنك تجاهل هذه الرسالة.",
        "sign": "فريق Genos",
    },
}

LOCALES = tuple(_COPY)


def _locale(user) -> str:
    lang = (getattr(user, "language", None) or "").strip().lower().split("-")[0]
    return lang if lang in _COPY else "en"


def due_keys(now: datetime):
    """Live keys that expire within `WARN_DAYS` and have not been warned about yet."""
    from origin.models.common.api_key_models import ApiKey  # noqa: PLC0415

    return ApiKey.objects.filter(
        revoked_at__isnull=True,
        expiry_notice_sent_at__isnull=True,
        expires_at__gt=now,
        expires_at__lte=now + timedelta(days=WARN_DAYS),
        user__is_active=True,
    )


def build_message(user, *, label: str, expires_at: datetime) -> dict:
    """Subject and template context in the owner's language. Pure: sends nothing."""
    locale = _locale(user)
    copy = _COPY[locale]
    # One line, bounded: a name is typed by a member and must not bend the mail.
    safe_label = " ".join(str(label or "").split())[:80]
    fields = {
        "name": (getattr(user, "first_name", "") or getattr(user, "username", "") or "").strip(),
        "label": safe_label,
        "when": expires_at.strftime("%Y-%m-%d"),
    }
    return {
        "subject": copy["subject"].format(**fields),
        "context": {
            "lang": locale,
            "dir": "rtl" if locale in _RTL else "ltr",
            "heading": copy["heading"],
            "greeting": copy["greeting"].format(**fields),
            "body": copy["body"].format(**fields),
            "ok": copy["ok"],
            "undo": copy["undo"],
            "sign": copy["sign"],
        },
    }


def count_due(now: datetime) -> int:
    return due_keys(now).count()


def send_due(now: datetime) -> tuple[int, int]:
    """Email each due key's owner once. Returns (sent, failed). Counts only, never a name."""
    from origin.models.common.api_key_models import ApiKey  # noqa: PLC0415

    sent = failed = 0
    for key in due_keys(now).select_related("user"):
        # Claim first: an overlapping run finds the row already claimed.
        claimed = ApiKey.objects.filter(pk=key.pk, expiry_notice_sent_at__isnull=True).update(
            expiry_notice_sent_at=now
        )
        if not claimed:
            continue
        try:
            user = key.user
            if not user.email:
                raise ValueError("owner has no address")
            message = build_message(user, label=key.name, expires_at=key.expires_at)
            send_templated_email(
                to=user.email,
                subject=message["subject"],
                template_base="credential_created",
                context=message["context"],
            )
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one owner's failure never stops the pass
            ApiKey.objects.filter(pk=key.pk).update(expiry_notice_sent_at=None)
            failed += 1
            logger.warning("API key expiry notice failed: %s", describe_exception(exc))
    return sent, failed
