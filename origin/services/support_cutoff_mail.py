"""Tell a person by email that Genos support cut something of theirs off (MIP-4309): their API
key, their connected AI app, or the webhooks of their team.

Sent only when the operator asks (`operator_cutoff ... --notify`), so it can be held while an
incident is looked into. A notice about access, so no email setting switches it off. It names what
was cut and when, and who to write to: never the reason, the operator, a secret or an address (a
webhook is named by its host). In the app's seven languages (the recipient's); anything else reads
English.

Sent while the command runs, not from a background thread, which would die with the process.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone

from origin.services import credential_alert
from origin.services.contact_form import DEFAULT_SUPPORT_EMAIL
from origin.services.email import send_templated_email

KIND_API_KEY = "api_key"
KIND_CONNECTION = "connection"
KIND_WEBHOOK = "webhook"

MAX_NAMES = 5

_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
# `www.` starts a link whatever follows, digits too.
_WWW = re.compile(r"\bwww\.\S", re.IGNORECASE)

# `{when}`, `{label}` (one thing), `{labels}` (several), `{team}` and `{support}` are filled in.
# `effect` is the second paragraph and `todo` the third; either may be missing.
_COPY: dict[str, dict] = {
    "en": {
        "greeting": "Hi {name},",
        "sign": "The Genos team",
        KIND_API_KEY: {
            "subject": "Genos support revoked your API key",
            "subjects": "Genos support revoked your API keys",
            "heading": "API key revoked",
            "body": 'Genos support revoked your API key "{label}" on {when} (UTC).',
            "bodies": "Genos support revoked these API keys of yours on {when} (UTC): {labels}.",
            "effect": "Scripts and apps that use it no longer work.",
            "effects": "Scripts and apps that use them no longer work.",
            "todo": "Before you make a new one, write to {support}.",
        },
        KIND_CONNECTION: {
            "subject": "Genos support disconnected an AI app from your account",
            "subjects": "Genos support disconnected AI apps from your account",
            "heading": "AI app disconnected",
            "body": 'Genos support disconnected "{label}" from your account on {when} (UTC).',
            "bodies": (
                "Genos support disconnected these AI apps from your account on {when} (UTC): "
                "{labels}."
            ),
            "todo": "Before you connect it again, write to {support}.",
            "todos": "Before you connect them again, write to {support}.",
        },
        KIND_WEBHOOK: {
            "subject": "Genos support switched off webhooks of {team}",
            "heading": "Webhooks switched off",
            "body": "Genos support switched off webhooks of {team} on {when} (UTC).",
            "effect": "They sent to: {labels}.",
            "todo": "Before you add one again, write to {support}.",
        },
    },
    "ja": {
        "greeting": "{name} さん",
        "sign": "Genos チーム",
        KIND_API_KEY: {
            "subject": "Genos サポートがお使いの API キーを無効にしました",
            "heading": "API キーを無効にしました",
            "body": "{when}（UTC）、Genos サポートが API キー「{label}」を無効にしました。",
            "bodies": "{when}（UTC）、Genos サポートが次の API キーを無効にしました: {labels}",
            "effect": "このキーを使うスクリプトやアプリは動かなくなります。",
            "effects": "これらのキーを使うスクリプトやアプリは動かなくなります。",
            "todo": "新しいキーを作る前に、{support} までご連絡ください。",
        },
        KIND_CONNECTION: {
            "subject": "Genos サポートがお使いのアカウントから AI アプリの連携を解除しました",
            "heading": "AI アプリの連携を解除しました",
            "body": "{when}（UTC）、Genos サポートが「{label}」とアカウントの連携を解除しました。",
            "bodies": (
                "{when}（UTC）、Genos サポートが次の AI アプリとアカウントの連携を解除しました: "
                "{labels}"
            ),
            "todo": "もう一度連携する前に、{support} までご連絡ください。",
        },
        KIND_WEBHOOK: {
            "subject": "Genos サポートがチーム「{team}」の Webhook を停止しました",
            "heading": "Webhook を停止しました",
            "body": "{when}（UTC）、Genos サポートがチーム「{team}」の Webhook を停止しました。",
            "effect": "送信先: {labels}",
            "todo": "もう一度追加する前に、{support} までご連絡ください。",
        },
    },
    "zh": {
        "greeting": "{name}，您好：",
        "sign": "Genos 团队",
        KIND_API_KEY: {
            "subject": "Genos 支持团队撤销了您的 API 密钥",
            "heading": "API 密钥已撤销",
            "body": "{when}（UTC），Genos 支持团队撤销了您的 API 密钥“{label}”。",
            "bodies": "{when}（UTC），Genos 支持团队撤销了您的以下 API 密钥：{labels}。",
            "effect": "使用该密钥的脚本和应用将无法继续工作。",
            "effects": "使用这些密钥的脚本和应用将无法继续工作。",
            "todo": "在创建新密钥之前，请写信至 {support}。",
        },
        KIND_CONNECTION: {
            "subject": "Genos 支持团队从您的账户断开了 AI 应用",
            "heading": "AI 应用已断开",
            "body": "{when}（UTC），Genos 支持团队从您的账户断开了“{label}”。",
            "bodies": "{when}（UTC），Genos 支持团队从您的账户断开了以下 AI 应用：{labels}。",
            "todo": "在重新连接之前，请写信至 {support}。",
        },
        KIND_WEBHOOK: {
            "subject": "Genos 支持团队停用了团队“{team}”的 webhook",
            "heading": "Webhook 已停用",
            "body": "{when}（UTC），Genos 支持团队停用了团队“{team}”的 webhook。",
            "effect": "发送目标：{labels}。",
            "todo": "在重新添加之前，请写信至 {support}。",
        },
    },
    "es": {
        "greeting": "Hola, {name}:",
        "sign": "El equipo de Genos",
        KIND_API_KEY: {
            "subject": "El soporte de Genos revocó tu clave de API",
            "subjects": "El soporte de Genos revocó tus claves de API",
            "heading": "Clave de API revocada",
            "body": 'El soporte de Genos revocó tu clave de API "{label}" el {when} (UTC).',
            "bodies": "El soporte de Genos revocó estas claves de API tuyas el {when} (UTC): {labels}.",
            "effect": "Los scripts y las apps que la usan han dejado de funcionar.",
            "effects": "Los scripts y las apps que las usan han dejado de funcionar.",
            "todo": "Antes de crear una nueva, escribe a {support}.",
        },
        KIND_CONNECTION: {
            "subject": "El soporte de Genos desconectó una app de IA de tu cuenta",
            "subjects": "El soporte de Genos desconectó apps de IA de tu cuenta",
            "heading": "App de IA desconectada",
            "body": 'El soporte de Genos desconectó "{label}" de tu cuenta el {when} (UTC).',
            "bodies": (
                "El soporte de Genos desconectó estas apps de IA de tu cuenta el {when} (UTC): "
                "{labels}."
            ),
            "todo": "Antes de volver a conectarla, escribe a {support}.",
            "todos": "Antes de volver a conectarlas, escribe a {support}.",
        },
        KIND_WEBHOOK: {
            "subject": "El soporte de Genos desactivó webhooks de {team}",
            "heading": "Webhooks desactivados",
            "body": "El soporte de Genos desactivó webhooks de {team} el {when} (UTC).",
            "effect": "Enviaban a: {labels}.",
            "todo": "Antes de volver a añadir uno, escribe a {support}.",
        },
    },
    "fr": {
        "greeting": "Bonjour {name},",
        "sign": "L'équipe Genos",
        KIND_API_KEY: {
            "subject": "L'assistance Genos a révoqué votre clé API",
            "subjects": "L'assistance Genos a révoqué vos clés API",
            "heading": "Clé API révoquée",
            "body": "L'assistance Genos a révoqué votre clé API « {label} » le {when} (UTC).",
            "bodies": "L'assistance Genos a révoqué ces clés API le {when} (UTC) : {labels}.",
            "effect": "Les scripts et les applications qui l'utilisent ne fonctionnent plus.",
            "effects": "Les scripts et les applications qui les utilisent ne fonctionnent plus.",
            "todo": "Avant d'en créer une nouvelle, écrivez à {support}.",
        },
        KIND_CONNECTION: {
            "subject": "L'assistance Genos a déconnecté une application d'IA de votre compte",
            "subjects": "L'assistance Genos a déconnecté des applications d'IA de votre compte",
            "heading": "Application d'IA déconnectée",
            "body": "L'assistance Genos a déconnecté « {label} » de votre compte le {when} (UTC).",
            "bodies": (
                "L'assistance Genos a déconnecté ces applications d'IA de votre compte le {when} "
                "(UTC) : {labels}."
            ),
            "todo": "Avant de la reconnecter, écrivez à {support}.",
            "todos": "Avant de les reconnecter, écrivez à {support}.",
        },
        KIND_WEBHOOK: {
            "subject": "L'assistance Genos a désactivé des webhooks de {team}",
            "heading": "Webhooks désactivés",
            "body": "L'assistance Genos a désactivé des webhooks de {team} le {when} (UTC).",
            "effect": "Ils envoyaient à : {labels}.",
            "todo": "Avant d'en ajouter un à nouveau, écrivez à {support}.",
        },
    },
    "hi": {
        "greeting": "नमस्ते {name},",
        "sign": "Genos टीम",
        KIND_API_KEY: {
            "subject": "Genos सपोर्ट ने आपकी API कुंजी रद्द कर दी",
            "subjects": "Genos सपोर्ट ने आपकी API कुंजियाँ रद्द कर दीं",
            "heading": "API कुंजी रद्द की गई",
            "body": '{when} (UTC) को Genos सपोर्ट ने आपकी API कुंजी "{label}" रद्द कर दी।',
            "bodies": "{when} (UTC) को Genos सपोर्ट ने आपकी ये API कुंजियाँ रद्द कर दीं: {labels}।",
            "effect": "इसे इस्तेमाल करने वाली स्क्रिप्ट और ऐप अब काम नहीं करेंगे।",
            "effects": "इन्हें इस्तेमाल करने वाली स्क्रिप्ट और ऐप अब काम नहीं करेंगे।",
            "todo": "नई कुंजी बनाने से पहले {support} पर लिखें।",
        },
        KIND_CONNECTION: {
            "subject": "Genos सपोर्ट ने आपके खाते से एक AI ऐप डिस्कनेक्ट कर दिया",
            "subjects": "Genos सपोर्ट ने आपके खाते से AI ऐप डिस्कनेक्ट कर दिए",
            "heading": "AI ऐप डिस्कनेक्ट किया गया",
            "body": '{when} (UTC) को Genos सपोर्ट ने आपके खाते से "{label}" डिस्कनेक्ट कर दिया।',
            "bodies": "{when} (UTC) को Genos सपोर्ट ने आपके खाते से ये AI ऐप डिस्कनेक्ट कर दिए: {labels}।",
            "todo": "दोबारा कनेक्ट करने से पहले {support} पर लिखें।",
        },
        KIND_WEBHOOK: {
            "subject": "Genos सपोर्ट ने {team} के webhook बंद कर दिए",
            "heading": "Webhook बंद किए गए",
            "body": "{when} (UTC) को Genos सपोर्ट ने {team} के webhook बंद कर दिए।",
            "effect": "ये यहाँ भेजते थे: {labels}।",
            "todo": "दोबारा जोड़ने से पहले {support} पर लिखें।",
        },
    },
    "ar": {
        "greeting": "مرحبًا {name}،",
        "sign": "فريق Genos",
        KIND_API_KEY: {
            "subject": "ألغى دعم Genos مفتاح API الخاص بك",
            "subjects": "ألغى دعم Genos مفاتيح API الخاصة بك",
            "heading": "تم إلغاء مفتاح API",
            "body": 'ألغى دعم Genos مفتاح API "{label}" الخاص بك بتاريخ {when} (UTC).',
            "bodies": "ألغى دعم Genos مفاتيح API التالية الخاصة بك بتاريخ {when} (UTC): {labels}.",
            "effect": "لم تعد البرامج النصية والتطبيقات التي تستخدمه تعمل.",
            "effects": "لم تعد البرامج النصية والتطبيقات التي تستخدمها تعمل.",
            "todo": "قبل إنشاء مفتاح جديد، راسلنا على {support}.",
        },
        KIND_CONNECTION: {
            "subject": "فصل دعم Genos تطبيق ذكاء اصطناعي عن حسابك",
            "subjects": "فصل دعم Genos تطبيقات ذكاء اصطناعي عن حسابك",
            "heading": "تم فصل تطبيق الذكاء الاصطناعي",
            "body": 'فصل دعم Genos التطبيق "{label}" عن حسابك بتاريخ {when} (UTC).',
            "bodies": "فصل دعم Genos التطبيقات التالية عن حسابك بتاريخ {when} (UTC): {labels}.",
            "todo": "قبل ربطه من جديد، راسلنا على {support}.",
            "todos": "قبل ربطها من جديد، راسلنا على {support}.",
        },
        KIND_WEBHOOK: {
            "subject": "أوقف دعم Genos عناوين webhook في {team}",
            "heading": "تم إيقاف webhooks",
            "body": "أوقف دعم Genos عناوين webhook في {team} بتاريخ {when} (UTC).",
            "effect": "كانت ترسل إلى: {labels}.",
            "todo": "قبل إضافة عنوان من جديد، راسلنا على {support}.",
        },
    },
}

LOCALES = tuple(_COPY)


def _one_line(text) -> str:
    # Names are typed by people: one line each, and short.
    return " ".join(str(text or "").split())[:80]


def _looks_like_address(text: str) -> bool:
    """Whether a mail program could read part of `text` as a web address: a scheme, `www.`, four
    numbers joined by dots, or a dot with something before it and two letters after it (any
    script)."""
    # As an address is read: full-width forms as plain ones, invisible characters gone.
    plain = "".join(
        c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf"
    ).replace("\u3002", ".")
    if "://" in plain or _WWW.search(plain) or _IPV4.search(plain):
        return True
    for i in range(1, len(plain) - 2):
        if plain[i] != "." or plain[i - 1] in " .":
            continue
        first, second = (unicodedata.category(c)[0] for c in plain[i + 1 : i + 3])
        # The second may be a vowel sign (a mark), as in some non-English endings.
        if first == "L" and second in "LM":
            return True
    return False


def _without_link(name: str) -> str:
    """`name`, or, when it looks like a web address, `name` with its dots written as `[.]`."""
    if not _looks_like_address(name):
        return name
    # Every character an address reads as a dot, the full-width ones too.
    dotted = "".join(
        "[.]" if unicodedata.normalize("NFKC", c) in (".", "\u3002") else c for c in name
    )
    return dotted.replace("://", "[:]//")


def build_message(user, *, kind: str, labels: list[str], when: datetime, team_name="") -> dict:
    """The subject and the template context, in the recipient's language. Sends nothing."""
    lang = (getattr(user, "language", None) or "").strip().lower().split("-")[0]
    lang = lang if lang in _COPY else "en"
    copy = _COPY[lang]
    names = [n for n in dict.fromkeys(_one_line(v) for v in labels) if n]
    # Somebody else chose an app's name. Key labels are the holder's own; hosts are meant to show.
    if kind == KIND_CONNECTION:
        names = [_without_link(n) for n in names]
    several = len(names) > 1 and kind != KIND_WEBHOOK
    listed = ", ".join(names[:MAX_NAMES]) + (" ..." if len(names) > MAX_NAMES else "")
    fields = {
        "name": user.username,
        "team": _one_line(team_name),
        "label": names[0] if names else "-",
        "labels": listed or "-",
        "when": when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "support": DEFAULT_SUPPORT_EMAIL,
    }

    def text(one: str, many: str = "") -> str:
        words = copy[kind]
        template = (several and words.get(many)) or words.get(one, "")
        return template.format(**fields)

    return {
        "subject": text("subject", "subjects"),
        "context": {
            "lang": lang,
            "dir": "rtl" if lang in credential_alert._RTL else "ltr",
            "heading": text("heading"),
            "greeting": copy["greeting"].format(**fields),
            "body": text("body", "bodies"),
            "ok": text("effect", "effects"),
            "undo": text("todo", "todos"),
            "sign": copy["sign"],
        },
    }


def send(user, *, kind: str, labels: list[str], when: datetime, team_name="") -> None:
    """Send it now. Raises what the mail send raises."""
    message = build_message(user, kind=kind, labels=labels, when=when, team_name=team_name)
    send_templated_email(
        to=user.email,
        subject=message["subject"],
        template_base="credential_created",
        context=message["context"],
    )
