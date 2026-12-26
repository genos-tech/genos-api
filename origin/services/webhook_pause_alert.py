"""Tell a team's owner that webhooks were paused, because the person who made them no longer manages
the team (MIP-3805). See `webhook_reach`.

Like the mail about a new key it is a notice about access, so no email setting switches it off. It
names the team, that person and the hosts, never an address or a secret. Sent after the commit, in
the background; it never raises. In the app's seven languages (the owner's); anything else reads
English.
"""

from __future__ import annotations

import logging

from django.db import transaction

from apis.request_id import describe_exception
from origin.services import credential_alert
from origin.services.email import send_templated_email

logger = logging.getLogger(__name__)

MAX_HOSTS = 5

_COPY: dict[str, dict] = {
    "en": {
        "subject": "Webhooks of your Genos team {team} were paused",
        "heading": "Webhooks were paused",
        "greeting": "Hi {name},",
        "body": (
            "{maker} no longer manages {team}, so Genos stopped the webhooks {maker} had added. "
            "They sent to: {hosts}."
        ),
        "ok": "If you do not need them, there is nothing to do.",
        "undo": (
            "If an integration still needs one, the owner or an editor of the team can add it again "
            "in Settings, under Developer."
        ),
        "sign": "The Genos team",
    },
    "ja": {
        "subject": "Genos のチーム「{team}」の Webhook を一時停止しました",
        "heading": "Webhook を一時停止しました",
        "greeting": "{name} さん",
        "body": (
            "{maker} さんがチーム「{team}」の管理者ではなくなったため、{maker} さんが追加した "
            "Webhook を停止しました。送信先: {hosts}"
        ),
        "ok": "不要な場合は、何もする必要はありません。",
        "undo": (
            "連携でまだ必要な場合は、チームのオーナーまたは編集者が、設定の「開発者」からもう一度"
            "追加してください。"
        ),
        "sign": "Genos チーム",
    },
    "zh": {
        "subject": "您的 Genos 团队“{team}”的 webhook 已暂停",
        "heading": "Webhook 已暂停",
        "greeting": "{name}，您好：",
        "body": (
            "{maker} 不再管理团队“{team}”，因此 Genos 停止了 {maker} 添加的 webhook。发送目标：{hosts}。"
        ),
        "ok": "如果不再需要，无需处理。",
        "undo": "如果某个集成仍然需要，团队所有者或编辑者可以在设置的“开发者”中重新添加。",
        "sign": "Genos 团队",
    },
    "es": {
        "subject": "Se pausaron webhooks de tu equipo {team} en Genos",
        "heading": "Se pausaron webhooks",
        "greeting": "Hola, {name}:",
        "body": (
            "{maker} ya no administra {team}, así que Genos detuvo los webhooks que había añadido. "
            "Enviaban a: {hosts}."
        ),
        "ok": "Si no los necesitas, no tienes que hacer nada.",
        "undo": (
            "Si una integración todavía necesita alguno, el propietario o un editor del equipo puede "
            "volver a añadirlo en Ajustes, en Desarrollador."
        ),
        "sign": "El equipo de Genos",
    },
    "fr": {
        "subject": "Des webhooks de votre équipe Genos {team} ont été mis en pause",
        "heading": "Des webhooks ont été mis en pause",
        "greeting": "Bonjour {name},",
        "body": (
            "{maker} ne gère plus {team} : Genos a donc arrêté les webhooks que cette personne avait "
            "ajoutés. Ils envoyaient à : {hosts}."
        ),
        "ok": "Si vous n'en avez pas besoin, il n'y a rien à faire.",
        "undo": (
            "Si une intégration en a encore besoin, le propriétaire ou un éditeur de l'équipe peut en "
            "ajouter un à nouveau dans les Paramètres, sous Développeur."
        ),
        "sign": "L'équipe Genos",
    },
    "hi": {
        "subject": "आपकी Genos टीम {team} के webhook रोक दिए गए",
        "heading": "Webhook रोक दिए गए",
        "greeting": "नमस्ते {name},",
        "body": (
            "{maker} अब {team} को मैनेज नहीं करते, इसलिए Genos ने उनके जोड़े हुए webhook रोक दिए हैं। "
            "ये यहाँ भेजते थे: {hosts}।"
        ),
        "ok": "अगर आपको इनकी ज़रूरत नहीं है, तो कुछ करने की ज़रूरत नहीं है।",
        "undo": (
            "अगर किसी इंटीग्रेशन को अब भी इसकी ज़रूरत है, तो टीम का मालिक या एडिटर सेटिंग्स में "
            "डेवलपर के अंदर इसे फिर से जोड़ सकता है।"
        ),
        "sign": "Genos टीम",
    },
    "ar": {
        "subject": "تم إيقاف webhooks في فريقك {team} على Genos مؤقتًا",
        "heading": "تم إيقاف webhooks مؤقتًا",
        "greeting": "مرحبًا {name}،",
        "body": (
            "لم يعد {maker} يدير {team}، لذلك أوقف Genos عناوين webhook التي أضافها. "
            "كانت ترسل إلى: {hosts}."
        ),
        "ok": "إذا لم تكن بحاجة إليها، فلا حاجة لأي إجراء.",
        "undo": (
            "إذا كان أحد التكاملات ما زال بحاجة إليها، فيمكن لمالك الفريق أو أحد المحررين إضافتها "
            "من جديد في الإعدادات ضمن قسم المطوّر."
        ),
        "sign": "فريق Genos",
    },
}

LOCALES = tuple(_COPY)


def build_message(owner, *, team_name: str, maker_name: str, hosts: list[str]) -> dict:
    """The subject and the template context, in the owner's language. Sends nothing."""
    lang = (getattr(owner, "language", None) or "").strip().lower().split("-")[0]
    lang = lang if lang in _COPY else "en"
    shown = [h for h in dict.fromkeys(hosts) if h]
    listed = ", ".join(shown[:MAX_HOSTS]) + (" ..." if len(shown) > MAX_HOSTS else "")
    # Names are typed by people: one line each, and short.
    fields = {
        "name": owner.username,
        "team": " ".join(str(team_name or "").split())[:80],
        "maker": " ".join(str(maker_name or "").split())[:80],
        "hosts": listed or "-",
    }
    text = {key: value.format(**fields) for key, value in _COPY[lang].items()}
    subject = text.pop("subject")
    direction = "rtl" if lang in credential_alert._RTL else "ltr"
    return {"subject": subject, "context": {"lang": lang, "dir": direction, **text}}


def notify_owner(team_id, *, maker_id, hosts: list[str]) -> None:
    transaction.on_commit(
        lambda: credential_alert._spawn(lambda: _send(team_id, maker_id, hosts)), robust=True
    )


def _send(team_id, maker_id, hosts: list[str]) -> None:
    from origin.models.common.team_models import TeamMaster  # noqa: PLC0415
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    try:
        team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
        owner = team and CustomUser.objects.filter(pk=team.owner_id, is_active=True).first()
        if not owner or not owner.email or owner.pk == maker_id:
            return
        maker = CustomUser.objects.filter(pk=maker_id).first()
        message = build_message(
            owner,
            team_name=team.team_name,
            maker_name=maker.username if maker else "?",
            hosts=hosts,
        )
        send_templated_email(
            to=owner.email,
            subject=message["subject"],
            template_base="credential_created",
            context=message["context"],
        )
    except Exception as exc:  # noqa: BLE001 - a notice never undoes what it reports
        logger.error("Webhook pause mail failed team=%s: %s", team_id, describe_exception(exc))
