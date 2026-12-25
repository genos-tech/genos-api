"""Tell the owner by email when two-factor sign-in changes (MIP-3093): turned off, a recovery code
used to sign in, or reset by an operator.

Same rules as `passkey_alert`: sent after the surrounding transaction commits, from a background
step, never raises, goes to the address the owner signed up with, is a security notice (no switch,
no email category), and never holds a secret. Sent from the security event (`security_events`), so
any code that records one of these events sends it. Greeting, "nothing to do" line and signature
are the credential emails'. The non-English texts are for a native-reader check.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from django.db import transaction

from apis.request_id import describe_exception
from origin.services import credential_alert
from origin.services.email import send_templated_email
from origin.services.user_time import stamp_for

logger = logging.getLogger(__name__)

DISABLED = "disabled"
RECOVERY_USED = "recovery_used"
RESET = "reset"  # by an operator
PASSKEYS_RESET = "passkeys_reset"  # an operator removed the passkeys, two-factor untouched
EVENTS = (DISABLED, RECOVERY_USED, RESET, PASSKEYS_RESET)

# locale -> event -> (subject, heading, body, what to do if it was not you)
_COPY: dict[str, dict[str, tuple[str, str, str, str]]] = {
    "en": {
        DISABLED: (
            "Two-factor sign-in was turned off on your Genos account",
            "Two-factor sign-in was turned off",
            "Two-factor sign-in was turned off on {when} (UTC).",
            "If this wasn't you, change your password, then turn two-factor sign-in on again in "
            "Settings > Security.",
        ),
        RECOVERY_USED: (
            "A recovery code was used to sign in to your Genos account",
            "A recovery code was used",
            "A recovery code was used to sign in on {when} (UTC). That code no longer works.",
            "If this wasn't you, change your password, then make new recovery codes in "
            "Settings > Security.",
        ),
        RESET: (
            "Two-factor sign-in was reset on your Genos account",
            "Two-factor sign-in was reset",
            "Genos support reset two-factor sign-in on your account on {when} (UTC). "
            "You were signed out everywhere.",
            "If you didn't ask for this, reset your password, then turn two-factor sign-in on "
            "again in Settings > Security.",
        ),
        PASSKEYS_RESET: (
            "The passkeys on your Genos account were removed",
            "Your passkeys were removed",
            "Genos support removed the passkeys on your account on {when} ({zone}). "
            "You were signed out everywhere.",
            "If you didn't ask for this, reset your password, then check Settings > Security.",
        ),
    },
    "ja": {
        DISABLED: (
            "Genos アカウントの2段階認証がオフになりました",
            "2段階認証がオフになりました",
            "{when} (UTC) に、2段階認証がオフになりました。",
            "心当たりがない場合は、パスワードを変更し、設定 > セキュリティで2段階認証をもう一度オンにしてください。",
        ),
        RECOVERY_USED: (
            "Genos アカウントへのサインインにリカバリーコードが使われました",
            "リカバリーコードが使われました",
            "{when} (UTC) に、リカバリーコードを使ったサインインがありました。そのコードは使えなくなりました。",
            "心当たりがない場合は、パスワードを変更し、設定 > セキュリティで新しいリカバリーコードを作成してください。",
        ),
        RESET: (
            "Genos アカウントの2段階認証がリセットされました",
            "2段階認証がリセットされました",
            "{when} (UTC) に、Genos サポートがお使いのアカウントの2段階認証をリセットしました。"
            "すべての端末からサインアウトされています。",
            "依頼した覚えがない場合は、パスワードを再設定し、設定 > セキュリティで2段階認証をもう一度オンにしてください。",
        ),
        PASSKEYS_RESET: (
            "Genos アカウントのパスキーが削除されました",
            "パスキーが削除されました",
            "{when} ({zone}) に、Genos サポートがお使いのアカウントのパスキーを削除しました。"
            "すべての端末からサインアウトされています。",
            "依頼した覚えがない場合は、パスワードを再設定し、設定 > セキュリティを確認してください。",
        ),
    },
    "zh": {
        DISABLED: (
            "您的 Genos 账户已关闭两步验证",
            "两步验证已关闭",
            "{when}（UTC），两步验证已关闭。",
            "如果不是您本人操作，请更改密码，然后在“设置 > 安全”中重新开启两步验证。",
        ),
        RECOVERY_USED: (
            "有人使用恢复代码登录了您的 Genos 账户",
            "一个恢复代码已被使用",
            "{when}（UTC），有人使用恢复代码登录。该代码已失效。",
            "如果不是您本人操作，请更改密码，然后在“设置 > 安全”中生成新的恢复代码。",
        ),
        RESET: (
            "您的 Genos 账户的两步验证已重置",
            "两步验证已重置",
            "{when}（UTC），Genos 支持团队重置了您账户的两步验证。您已在所有设备上退出登录。",
            "如果您没有提出此请求，请重置密码，然后在“设置 > 安全”中重新开启两步验证。",
        ),
        PASSKEYS_RESET: (
            "您的 Genos 账户的通行密钥已移除",
            "您的通行密钥已移除",
            "{when}（{zone}），Genos 支持团队移除了您账户的通行密钥。您已在所有设备上退出登录。",
            "如果您没有提出此请求，请重置密码，然后检查“设置 > 安全”。",
        ),
    },
    "es": {
        DISABLED: (
            "Se desactivó la verificación en dos pasos de tu cuenta de Genos",
            "Verificación en dos pasos desactivada",
            "El {when} (UTC) se desactivó la verificación en dos pasos.",
            "Si no fuiste tú, cambia tu contraseña y vuelve a activar la verificación en dos pasos "
            "en Ajustes > Seguridad.",
        ),
        RECOVERY_USED: (
            "Se usó un código de recuperación para entrar en tu cuenta de Genos",
            "Se usó un código de recuperación",
            "El {when} (UTC) se usó un código de recuperación para iniciar sesión. Ese código ya "
            "no sirve.",
            "Si no fuiste tú, cambia tu contraseña y genera códigos nuevos en Ajustes > Seguridad.",
        ),
        RESET: (
            "Se restableció la verificación en dos pasos de tu cuenta de Genos",
            "Verificación en dos pasos restablecida",
            "El {when} (UTC) el soporte de Genos restableció la verificación en dos pasos de tu "
            "cuenta. Se cerraron todas tus sesiones.",
            "Si no lo pediste, restablece tu contraseña y vuelve a activar la verificación en dos "
            "pasos en Ajustes > Seguridad.",
        ),
        PASSKEYS_RESET: (
            "Se eliminaron las llaves de acceso de tu cuenta de Genos",
            "Se eliminaron tus llaves de acceso",
            "El {when} ({zone}) el soporte de Genos eliminó las llaves de acceso de tu cuenta. Se "
            "cerraron todas tus sesiones.",
            "Si no lo pediste, restablece tu contraseña y revisa Ajustes > Seguridad.",
        ),
    },
    "fr": {
        DISABLED: (
            "La validation en deux étapes de votre compte Genos a été désactivée",
            "Validation en deux étapes désactivée",
            "La validation en deux étapes a été désactivée le {when} (UTC).",
            "Si ce n'était pas vous, changez votre mot de passe, puis réactivez la validation en "
            "deux étapes dans Paramètres > Sécurité.",
        ),
        RECOVERY_USED: (
            "Un code de récupération a servi à se connecter à votre compte Genos",
            "Un code de récupération a été utilisé",
            "Un code de récupération a servi à se connecter le {when} (UTC). Ce code ne "
            "fonctionne plus.",
            "Si ce n'était pas vous, changez votre mot de passe, puis générez de nouveaux codes "
            "dans Paramètres > Sécurité.",
        ),
        RESET: (
            "La validation en deux étapes de votre compte Genos a été réinitialisée",
            "Validation en deux étapes réinitialisée",
            "L'assistance Genos a réinitialisé la validation en deux étapes de votre compte le "
            "{when} (UTC). Toutes vos sessions ont été fermées.",
            "Si vous ne l'avez pas demandé, réinitialisez votre mot de passe, puis réactivez la "
            "validation en deux étapes dans Paramètres > Sécurité.",
        ),
        PASSKEYS_RESET: (
            "Les clés d'accès de votre compte Genos ont été supprimées",
            "Vos clés d'accès ont été supprimées",
            "L'assistance Genos a supprimé les clés d'accès de votre compte le {when} ({zone}). "
            "Toutes vos sessions ont été fermées.",
            "Si vous ne l'avez pas demandé, réinitialisez votre mot de passe, puis vérifiez "
            "Paramètres > Sécurité.",
        ),
    },
    "hi": {
        DISABLED: (
            "आपके Genos खाते पर दो-चरणीय साइन-इन बंद कर दिया गया",
            "दो-चरणीय साइन-इन बंद कर दिया गया",
            "{when} (UTC) को दो-चरणीय साइन-इन बंद किया गया।",
            "अगर यह आपने नहीं किया, तो अपना पासवर्ड बदलें, फिर सेटिंग > सुरक्षा में दो-चरणीय साइन-इन दोबारा चालू करें।",
        ),
        RECOVERY_USED: (
            "आपके Genos खाते में साइन-इन के लिए एक रिकवरी कोड इस्तेमाल हुआ",
            "एक रिकवरी कोड इस्तेमाल हुआ",
            "{when} (UTC) को एक रिकवरी कोड से साइन-इन किया गया। वह कोड अब काम नहीं करेगा।",
            "अगर यह आपने नहीं किया, तो अपना पासवर्ड बदलें, फिर सेटिंग > सुरक्षा में नए रिकवरी कोड बनाएँ।",
        ),
        RESET: (
            "आपके Genos खाते का दो-चरणीय साइन-इन रीसेट किया गया",
            "दो-चरणीय साइन-इन रीसेट किया गया",
            "{when} (UTC) को Genos सहायता टीम ने आपके खाते का दो-चरणीय साइन-इन रीसेट किया। आपको हर जगह से साइन आउट कर दिया गया है।",
            "अगर आपने इसका अनुरोध नहीं किया था, तो अपना पासवर्ड रीसेट करें, फिर सेटिंग > सुरक्षा में दो-चरणीय साइन-इन दोबारा चालू करें।",
        ),
        PASSKEYS_RESET: (
            "आपके Genos खाते की पासकी हटा दी गईं",
            "आपकी पासकी हटा दी गईं",
            "{when} ({zone}) को Genos सहायता टीम ने आपके खाते की पासकी हटाईं। आपको हर जगह से साइन आउट कर दिया गया है।",
            "अगर आपने इसका अनुरोध नहीं किया था, तो अपना पासवर्ड रीसेट करें, फिर सेटिंग > सुरक्षा देखें।",
        ),
    },
    "ar": {
        DISABLED: (
            "تم إيقاف التحقق بخطوتين في حسابك على Genos",
            "تم إيقاف التحقق بخطوتين",
            "تم إيقاف التحقق بخطوتين في {when} (UTC).",
            "إذا لم تكن أنت، فغيّر كلمة المرور ثم أعد تشغيل التحقق بخطوتين من الإعدادات > الأمان.",
        ),
        RECOVERY_USED: (
            "تم استخدام رمز استرداد لتسجيل الدخول إلى حسابك على Genos",
            "تم استخدام رمز استرداد",
            "تم تسجيل الدخول برمز استرداد في {when} (UTC). لم يعد هذا الرمز صالحًا.",
            "إذا لم تكن أنت، فغيّر كلمة المرور ثم أنشئ رموز استرداد جديدة من الإعدادات > الأمان.",
        ),
        RESET: (
            "تمت إعادة ضبط التحقق بخطوتين في حسابك على Genos",
            "تمت إعادة ضبط التحقق بخطوتين",
            "أعاد دعم Genos ضبط التحقق بخطوتين في حسابك في {when} (UTC). تم تسجيل خروجك من كل الأجهزة.",
            "إذا لم تطلب ذلك، فأعد تعيين كلمة المرور ثم أعد تشغيل التحقق بخطوتين من الإعدادات > الأمان.",
        ),
        PASSKEYS_RESET: (
            "تمت إزالة مفاتيح المرور من حسابك على Genos",
            "تمت إزالة مفاتيح المرور",
            "أزال دعم Genos مفاتيح المرور من حسابك في {when} ({zone}). تم تسجيل خروجك من كل الأجهزة.",
            "إذا لم تطلب ذلك، فأعد تعيين كلمة المرور ثم راجع الإعدادات > الأمان.",
        ),
    },
}

LOCALES = tuple(_COPY)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def build_message(user, *, event: str, when: datetime) -> dict:
    """The subject and template context in the owner's language. Pure: sends nothing."""
    locale = credential_alert._locale(user)
    if locale not in _COPY:
        locale = "en"
    shared = credential_alert._COPY[locale]
    subject, heading, body, undo = _COPY[locale][event]
    if event == PASSKEYS_RESET:  # like the other passkey mails (`passkey_alert`)
        stamp, zone = stamp_for(user, when)
    else:
        stamp, zone = when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M"), "UTC"
    return {
        "subject": subject,
        "context": {
            "lang": locale,
            "dir": "rtl" if locale in credential_alert._RTL else "ltr",
            "heading": heading,
            "greeting": shared["greeting"].format(name=user.username),
            "body": body.format(when=stamp, zone=zone),
            "ok": shared["ok"],
            "undo": undo,
            "sign": shared["sign"],
        },
    }


def _send(user_pk, *, event: str, when: datetime) -> None:
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    try:
        user = CustomUser.objects.filter(pk=user_pk, is_active=True).first()
        # GitHub accounts with no public address carry a placeholder one: nothing to send to.
        if user is None or not user.email or user.email.endswith(".noemail.local"):
            return
        message = build_message(user, event=event, when=when)
        send_templated_email(
            to=user.email,
            subject=message["subject"],
            template_base="credential_created",
            context=message["context"],
        )
    except Exception as exc:  # noqa: BLE001 - a notice never undoes what it reports
        logger.error(
            "Two-factor email failed event=%s user=%s: %s", event, user_pk, describe_exception(exc)
        )


def notify(user_pk, *, event: str) -> None:
    """Send the owner email after the commit, from a background step. Never raises."""
    try:
        if event not in EVENTS or not user_pk:
            return
        when = _now()
        transaction.on_commit(
            lambda: credential_alert._spawn(lambda: _send(user_pk, event=event, when=when)),
            robust=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Two-factor email failed event=%s: %s", event, describe_exception(exc))
