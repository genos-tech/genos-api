"""Tell a person by mail when somebody signs in to their account from a browser not seen for it
before, and when their data was downloaded (MIP-3834, decided by Ken on 2026-12-25).

Whoever holds a stolen session or password can use the account quietly; these mails reach the
person where that session cannot. Same rules as `credential_alert`: after the commit, in the
background, never raising, behind no email setting, no secret in them, the app's seven languages.

A browser is known by a random value in a cookie of its own (`known_browser`), kept here as a hash.
It is not a credential: it opens nothing and only says "this browser signed in here before". The
first browser of an account is taken as known without a mail, so nobody gets one for signing up.
A browser that keeps no cookies looks new every time: the same kind of browser from the same
network is told at most once a day.

The phone app has no cookie: every new phone session is a new sign-in and is told, except the
account's first sign-in (`after_app_signin`). Renewing a session is not a sign-in.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Optional

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction

from apis.request_id import describe_exception
from origin.models.common.known_browser_models import KnownBrowser
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.user_models import CustomUser
from origin.services import credential_alert, passkeys
from origin.services.contact_form import support_address
from origin.services.email import send_templated_email
from origin.services.security_events import client_ip
from origin.services.throttles import address_bucket
from origin.services.user_time import stamp_for

logger = logging.getLogger(__name__)

COOKIE = "known_browser"
# 400 days is the longest a browser keeps a cookie; every sign-in starts it again.
KEEP_DAYS = 400
_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
_AGAIN_AFTER = 24 * 3600

SIGNIN = "signin"
EXPORT = "export"

_COPY: dict[str, dict] = {
    "en": {
        SIGNIN: {
            "subject": "New sign-in to your Genos account",
            "heading": "New sign-in",
            "body": (
                "Somebody signed in to your account from a browser we have not seen before: "
                "{browser}, {when} ({zone})."
            ),
            "phone_body": (
                "Somebody signed in to your account in the Genos app on a phone: {when} ({zone})."
            ),
        },
        EXPORT: {
            "subject": "Your Genos data was downloaded",
            "heading": "Your data was downloaded",
            "body": "A copy of your Genos data was downloaded: {browser}, {when} ({zone}).",
        },
        "greeting": "Hi {name},",
        "ok": "If this was you, there is nothing to do.",
        "undo": (
            'If it was not you, choose "Forgot password?" on {url} now. A new password signs out '
            "every browser and ends all connected AI apps and API keys."
        ),
        "undo_provider": (
            "If it was not you, secure the Google or GitHub account you sign in with, and write to "
            "{support}."
        ),
        "sign": "The Genos team",
    },
    "ja": {
        SIGNIN: {
            "subject": "Genos アカウントへの新しいサインイン",
            "heading": "新しいサインイン",
            "body": (
                "これまでに使われたことのないブラウザから、アカウントにサインインがありました: "
                "{browser}、{when} ({zone})"
            ),
            "phone_body": (
                "スマートフォンの Genos アプリから、アカウントにサインインがありました: {when} ({zone})"
            ),
        },
        EXPORT: {
            "subject": "Genos のデータがダウンロードされました",
            "heading": "データがダウンロードされました",
            "body": "Genos のデータのコピーがダウンロードされました: {browser}、{when} ({zone})",
        },
        "greeting": "{name} さん",
        "ok": "ご自身の操作であれば、何もする必要はありません。",
        "undo": (
            "心当たりがない場合は、すぐに {url} の「パスワードをお忘れですか？」からパスワードを"
            "リセットしてください。すべてのブラウザがサインアウトされ、連携中の AI アプリと "
            "API キーがすべて無効になります。"
        ),
        "undo_provider": (
            "心当たりがない場合は、サインインに使っている Google または GitHub アカウントを保護し、"
            "{support} までご連絡ください。"
        ),
        "sign": "Genos チーム",
    },
    "zh": {
        SIGNIN: {
            "subject": "您的 Genos 账户有新的登录",
            "heading": "新的登录",
            "body": "您的账户在一个从未使用过的浏览器上登录：{browser}，{when}（{zone}）。",
            "phone_body": "您的账户在手机上的 Genos 应用中登录：{when}（{zone}）。",
        },
        EXPORT: {
            "subject": "您的 Genos 数据已被下载",
            "heading": "您的数据已被下载",
            "body": "您的 Genos 数据副本已被下载：{browser}，{when}（{zone}）。",
        },
        "greeting": "{name}，您好：",
        "ok": "如果是您本人操作，无需处理。",
        "undo": (
            "如果不是您本人操作，请立即在 {url} 点击“忘记密码？”重置密码。重置后，所有浏览器都会"
            "退出登录，所有已连接的 AI 应用和 API 密钥都会失效。"
        ),
        "undo_provider": (
            "如果不是您本人操作，请保护您用来登录的 Google 或 GitHub 账户，并联系 {support}。"
        ),
        "sign": "Genos 团队",
    },
    "es": {
        SIGNIN: {
            "subject": "Nuevo inicio de sesión en tu cuenta de Genos",
            "heading": "Nuevo inicio de sesión",
            "body": (
                "Se inició sesión en tu cuenta desde un navegador que no habíamos visto antes: "
                "{browser}, {when} ({zone})."
            ),
            "phone_body": (
                "Se inició sesión en tu cuenta en la app de Genos en un teléfono: {when} ({zone})."
            ),
        },
        EXPORT: {
            "subject": "Se descargaron tus datos de Genos",
            "heading": "Se descargaron tus datos",
            "body": "Se descargó una copia de tus datos de Genos: {browser}, {when} ({zone}).",
        },
        "greeting": "Hola, {name}:",
        "ok": "Si fuiste tú, no tienes que hacer nada.",
        "undo": (
            "Si no fuiste tú, elige ahora «¿Olvidaste tu contraseña?» en {url}. Una contraseña nueva "
            "cierra la sesión en todos los navegadores y termina todas las apps de IA conectadas y las "
            "claves de API."
        ),
        "undo_provider": (
            "Si no fuiste tú, protege la cuenta de Google o GitHub con la que inicias sesión y escribe "
            "a {support}."
        ),
        "sign": "El equipo de Genos",
    },
    "fr": {
        SIGNIN: {
            "subject": "Nouvelle connexion à votre compte Genos",
            "heading": "Nouvelle connexion",
            "body": (
                "Une connexion à votre compte a eu lieu depuis un navigateur que nous n'avions encore "
                "jamais vu : {browser}, {when} ({zone})."
            ),
            "phone_body": (
                "Une connexion à votre compte a eu lieu depuis l'application Genos sur un "
                "téléphone : {when} ({zone})."
            ),
        },
        EXPORT: {
            "subject": "Vos données Genos ont été téléchargées",
            "heading": "Vos données ont été téléchargées",
            "body": "Une copie de vos données Genos a été téléchargée : {browser}, {when} ({zone}).",
        },
        "greeting": "Bonjour {name},",
        "ok": "Si c'était vous, il n'y a rien à faire.",
        "undo": (
            "Si ce n'était pas vous, choisissez maintenant « Mot de passe oublié ? » sur {url}. Un "
            "nouveau mot de passe déconnecte tous les navigateurs et met fin à toutes les apps IA "
            "connectées et aux clés API."
        ),
        "undo_provider": (
            "Si ce n'était pas vous, sécurisez le compte Google ou GitHub avec lequel vous vous "
            "connectez et écrivez à {support}."
        ),
        "sign": "L'équipe Genos",
    },
    "hi": {
        SIGNIN: {
            "subject": "आपके Genos खाते में नया साइन-इन",
            "heading": "नया साइन-इन",
            "body": (
                "आपके खाते में एक ऐसे ब्राउज़र से साइन इन किया गया जिसे हमने पहले नहीं देखा: "
                "{browser}, {when} ({zone})।"
            ),
            "phone_body": ("आपके खाते में फ़ोन पर Genos ऐप से साइन इन किया गया: {when} ({zone})।"),
        },
        EXPORT: {
            "subject": "आपका Genos डेटा डाउनलोड किया गया",
            "heading": "आपका डेटा डाउनलोड किया गया",
            "body": "आपके Genos डेटा की एक कॉपी डाउनलोड की गई: {browser}, {when} ({zone})।",
        },
        "greeting": "नमस्ते {name},",
        "ok": "अगर यह आपने किया है, तो कुछ करने की ज़रूरत नहीं है।",
        "undo": (
            'अगर यह आपने नहीं किया, तो अभी {url} पर "पासवर्ड भूल गए?" चुनें। नया पासवर्ड हर ब्राउज़र को '
            "साइन आउट कर देता है और जुड़े हुए सभी AI ऐप और API कुंजियाँ बंद कर देता है।"
        ),
        "undo_provider": (
            "अगर यह आपने नहीं किया, तो जिस Google या GitHub खाते से आप साइन इन करते हैं उसे सुरक्षित करें "
            "और {support} पर लिखें।"
        ),
        "sign": "Genos टीम",
    },
    "ar": {
        SIGNIN: {
            "subject": "تسجيل دخول جديد إلى حسابك في Genos",
            "heading": "تسجيل دخول جديد",
            "body": (
                "تم تسجيل الدخول إلى حسابك من متصفح لم نره من قبل: {browser}، {when} ({zone})."
            ),
            "phone_body": ("تم تسجيل الدخول إلى حسابك من تطبيق Genos على هاتف: {when} ({zone})."),
        },
        EXPORT: {
            "subject": "تم تنزيل بياناتك في Genos",
            "heading": "تم تنزيل بياناتك",
            "body": "تم تنزيل نسخة من بياناتك في Genos: {browser}، {when} ({zone}).",
        },
        "greeting": "مرحبًا {name}،",
        "ok": "إذا كنت أنت من فعل ذلك، فلا حاجة لأي إجراء.",
        "undo": (
            'إذا لم تكن أنت، فاختر الآن "هل نسيت كلمة المرور؟" في {url}. كلمة المرور الجديدة تُسجّل '
            "الخروج من كل المتصفحات وتُنهي جميع تطبيقات الذكاء الاصطناعي المتصلة ومفاتيح API."
        ),
        "undo_provider": (
            "إذا لم تكن أنت، فأمّن حساب Google أو GitHub الذي تسجّل الدخول به، وراسلنا على {support}."
        ),
        "sign": "فريق Genos",
    },
}

LOCALES = tuple(_COPY)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def after_signin(request, response, user) -> None:
    """A browser signed in as `user`: `response` carries the session to it. Never raises: the
    sign-in stands whatever happens here."""
    if user is None or user.is_demo:
        return
    try:
        value = request.COOKIES.get(COOKIE, "")
        if not _VALUE.fullmatch(value):
            value = secrets.token_urlsafe(32)
        response.set_cookie(
            COOKIE,
            value,
            max_age=KEEP_DAYS * 24 * 3600,
            httponly=True,
            secure=settings.AUTH_COOKIE_SECURE,
            samesite=settings.AUTH_COOKIE_SAMESITE,
        )
        with transaction.atomic():  # a savepoint: an OAuth sign-in runs in a transaction
            seen = _see(user.pk, _hash(value))
        # This sign-in is in the security log already, so an earlier one makes two.
        if seen == _KNOWN or (seen == _FIRST and not _signed_in(user, times=2)):
            return
        if _told_today(request, user.pk):
            return
        _notify(user, SIGNIN, request)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("sign-in notice failed")


def after_app_signin(request, user) -> None:
    """The phone app opened a new session for `user`. Call it before this sign-in is written to
    the security log, which is read here for an earlier one. Never raises, like `after_signin`."""
    if user is None or user.is_demo:
        return
    try:
        signed_in_before = _signed_in(user, times=1)
        # The row stands for this sign-in: a browser used afterwards is not the account's first.
        with transaction.atomic():
            seen = _see(user.pk, _hash(secrets.token_urlsafe(32)))
        if seen != _FIRST or signed_in_before:
            _notify(user, SIGNIN, request, phone_app=True)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("sign-in notice failed")


def data_downloaded(request) -> None:
    _notify(request.user, EXPORT, request)


def _signed_in(user, *, times: int) -> bool:
    """Whether the security log has `times` sign-ins of `user`. An account older than the list of
    its browsers has none there, and its next sign-in is not its first."""
    events = SecurityEvent.objects.filter(
        actor_id=user.pk, action=SecurityAction.SIGNIN_SUCCEEDED
    ).values_list("pk", flat=True)
    return len(events[:times]) == times


_KNOWN, _FIRST, _NEW = "known", "first", "new"


def _see(user_id, token_hash: str) -> str:
    """Remembers the browser. `_FIRST`: no other one of this person is on the list."""
    now = datetime.now(timezone.utc)
    mine = KnownBrowser.objects.filter(user_id=user_id)
    if mine.filter(token_hash=token_hash).update(ts_last_seen_at=now):
        return _KNOWN
    first = not mine.exists()
    try:
        with transaction.atomic():
            KnownBrowser.objects.create(user_id=user_id, token_hash=token_hash, ts_last_seen_at=now)
    except IntegrityError:
        return _KNOWN  # the same browser, twice at once
    return _FIRST if first else _NEW


def _told_today(request, user_id) -> bool:
    kind = f"{_browser(request)}|{address_bucket(client_ip(request))}"
    try:
        # Only False is "there already". With the cache down the answer is None (it ignores its
        # errors) or an error: rather one mail too many.
        added = cache.add(f"signin-notice:{user_id}:{_hash(kind)[:16]}", 1, _AGAIN_AFTER)
    except Exception:  # noqa: BLE001
        return False
    return added is False


def _browser(request) -> str:
    return passkeys.device_name(request.META.get("HTTP_USER_AGENT"))


def _notify(user, kind: str, request, *, phone_app: bool = False) -> None:
    pk, moment = user.pk, datetime.now(timezone.utc)
    browser = None if phone_app else _browser(request)
    transaction.on_commit(
        lambda: credential_alert._spawn(lambda: _send(pk, kind, browser, moment)), robust=True
    )


def build_message(user, kind: str, *, browser: Optional[str], moment: datetime) -> dict:
    """The subject and the template context, in the person's language. Sends nothing.
    `browser` None is a sign-in in the phone app, which has a sentence of
    its own that names no kind of phone."""
    lang = (getattr(user, "language", None) or "").strip().lower().split("-")[0]
    lang = lang if lang in _COPY else "en"
    copy = _COPY[lang]
    when, zone = stamp_for(user, moment)
    fields = {
        "name": user.username,
        "browser": browser or "?",
        "when": when,
        "zone": zone,
        "url": f"{settings.FRONTEND_BASE_URL}/signin",
        "support": support_address(),
    }
    body = "phone_body" if kind == SIGNIN and browser is None else "body"
    undo = "undo" if user.has_usable_password() else "undo_provider"
    return {
        "subject": copy[kind]["subject"],
        "context": {
            "lang": lang,
            "dir": "rtl" if lang in credential_alert._RTL else "ltr",
            "heading": copy[kind]["heading"],
            "greeting": copy["greeting"].format(**fields),
            "body": copy[kind][body].format(**fields),
            "ok": copy["ok"],
            "undo": copy[undo].format(**fields),
            "sign": copy["sign"],
        },
    }


def _send(user_pk, kind: str, browser: Optional[str], moment: datetime) -> None:
    try:
        user = CustomUser.objects.filter(pk=user_pk, is_active=True).first()
        if user is None or not user.email:
            return
        message = build_message(user, kind, browser=browser, moment=moment)
        send_templated_email(
            to=user.email,
            subject=message["subject"],
            template_base="credential_created",
            context=message["context"],
        )
    except Exception as exc:  # noqa: BLE001 - a notice never undoes what it reports
        logger.error("Sign-in notice mail failed user=%s: %s", user_pk, describe_exception(exc))
