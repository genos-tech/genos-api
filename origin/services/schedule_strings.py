"""The fixed lines of a scheduled skill report (MIP-3936), in the app's seven UI languages.

Such a report is read by its schedule's owner alone (their Inbox, or a chat only they are in), so
it is in the owner's language (`User.language`, captured from the app); English when there is none.
"""

from __future__ import annotations

from typing import Any

from origin.search_engine.agent.languages import normalize_locale

DEFAULT_LOCALE = "en"

_EN = {
    "no_credits": (
        "Not run: you have no AI credits left this month. It runs again at its next time once "
        "your credits are back."
    ),
    "monthly_limit": (
        "Not run: Genos AI has reached its monthly limit. It runs again at its next time once the "
        "limit resets."
    ),
    "demo_limit": (
        "Not run: the demo's AI is at its limit for today. Create a free account to keep using "
        "Genos AI."
    ),
    "unavailable": "Not run: AI is not available right now. It runs again at its next time.",
    "failed_run": (
        "The skill run did not finish, so there is nothing to report. It is not charged."
    ),
    "failed_write": (
        "The skill asked to change something, which a scheduled run may not do (it only reads). "
        "It is not charged."
    ),
    "failed_empty": "The skill run gave no answer. It is not charged.",
    "stopped_early": "Stopped early: your AI credits ran out during the run. {summary}",
    "answer_below": "The skill's answer is below.",
    "posted_in": "Posted in {where}. Only you see this cost. {cost}",
    "a_chat": "a chat",
    "usage": "AI usage: {credits} credits.",
    "usage_at_least": "AI usage: at least {credits} credits.",
    "not_measured": "AI usage of this run was not measured.",
}

_JA = {
    "no_credits": (
        "実行していません: 今月のAIクレジットが残っていません。クレジットが戻れば、次の予定時刻にまた実行します。"
    ),
    "monthly_limit": (
        "実行していません: Genos AIが月間の上限に達しました。上限がリセットされたら、次の予定時刻にまた実行します。"
    ),
    "demo_limit": (
        "実行していません: デモのAIは本日の上限に達しました。無料アカウントを作成すると、Genos AIを引き続き使えます。"
    ),
    "unavailable": "実行していません: 現在AIを利用できません。次の予定時刻にまた実行します。",
    "failed_run": "スキルの実行が完了しなかったため、報告する内容はありません。料金はかかりません。",
    "failed_write": (
        "スキルが何かを変更しようとしましたが、定期実行では変更できません(読み取りのみ)。料金はかかりません。"
    ),
    "failed_empty": "スキルの実行から回答がありませんでした。料金はかかりません。",
    "stopped_early": "途中で停止しました: 実行中にAIクレジットがなくなりました。{summary}",
    "answer_below": "スキルの回答は以下のとおりです。",
    "posted_in": "{where}に投稿しました。このコストはあなただけに表示されます。{cost}",
    "a_chat": "チャット",
    "usage": "AI使用量: {credits}クレジット。",
    "usage_at_least": "AI使用量: {credits}クレジット以上。",
    "not_measured": "この実行のAI使用量は計測されませんでした。",
}

_ES = {
    "no_credits": (
        "No se ejecutó: no te quedan créditos de IA este mes. Volverá a ejecutarse a su próxima "
        "hora cuando recuperes créditos."
    ),
    "monthly_limit": (
        "No se ejecutó: Genos AI ha alcanzado su límite mensual. Volverá a ejecutarse a su próxima "
        "hora cuando se restablezca el límite."
    ),
    "demo_limit": (
        "No se ejecutó: la IA de la demo ha llegado a su límite de hoy. Crea una cuenta gratuita "
        "para seguir usando Genos AI."
    ),
    "unavailable": (
        "No se ejecutó: la IA no está disponible ahora. Volverá a ejecutarse a su próxima hora."
    ),
    "failed_run": (
        "La ejecución de la skill no terminó, así que no hay nada que informar. No se cobra."
    ),
    "failed_write": (
        "La skill pidió cambiar algo, y una ejecución programada no puede hacerlo (solo lee). "
        "No se cobra."
    ),
    "failed_empty": "La ejecución de la skill no dio ninguna respuesta. No se cobra.",
    "stopped_early": (
        "Se detuvo antes de tiempo: tus créditos de IA se agotaron durante la ejecución. {summary}"
    ),
    "answer_below": "La respuesta de la skill está abajo.",
    "posted_in": "Publicado en {where}. Solo tú ves este coste. {cost}",
    "a_chat": "un chat",
    "usage": "Uso de IA: {credits} créditos.",
    "usage_at_least": "Uso de IA: al menos {credits} créditos.",
    "not_measured": "No se midió el uso de IA de esta ejecución.",
}

_FR = {
    "no_credits": (
        "Non exécuté : il ne vous reste plus de crédits IA ce mois-ci. L'exécution reprendra à la "
        "prochaine échéance dès que vous aurez à nouveau des crédits."
    ),
    "monthly_limit": (
        "Non exécuté : Genos AI a atteint sa limite mensuelle. L'exécution reprendra à la "
        "prochaine échéance une fois la limite réinitialisée."
    ),
    "demo_limit": (
        "Non exécuté : l'IA de la démo a atteint sa limite pour aujourd'hui. Créez un compte "
        "gratuit pour continuer à utiliser Genos AI."
    ),
    "unavailable": (
        "Non exécuté : l'IA n'est pas disponible pour le moment. L'exécution reprendra à la "
        "prochaine échéance."
    ),
    "failed_run": (
        "L'exécution de la skill n'est pas allée au bout, il n'y a donc rien à signaler. Elle "
        "n'est pas facturée."
    ),
    "failed_write": (
        "La skill a demandé à modifier quelque chose, ce qu'une exécution planifiée ne peut pas "
        "faire (elle lit seulement). Elle n'est pas facturée."
    ),
    "failed_empty": "L'exécution de la skill n'a donné aucune réponse. Elle n'est pas facturée.",
    "stopped_early": (
        "Arrêt anticipé : vos crédits IA se sont épuisés pendant l'exécution. {summary}"
    ),
    "answer_below": "La réponse de la skill est ci-dessous.",
    "posted_in": "Publié dans {where}. Vous seul voyez ce coût. {cost}",
    "a_chat": "une discussion",
    "usage": "Utilisation de l'IA : {credits} crédits.",
    "usage_at_least": "Utilisation de l'IA : au moins {credits} crédits.",
    "not_measured": "L'utilisation de l'IA de cette exécution n'a pas été mesurée.",
}

_ZH = {
    "no_credits": "未运行：你本月的 AI 点数已用完。点数恢复后，将在下次预定时间再次运行。",
    "monthly_limit": "未运行：Genos AI 已达到月度上限。上限重置后，将在下次预定时间再次运行。",
    "demo_limit": "未运行：演示版的 AI 已达到今日上限。创建免费账户即可继续使用 Genos AI。",
    "unavailable": "未运行：AI 目前不可用。将在下次预定时间再次运行。",
    "failed_run": "技能运行未完成，因此没有可报告的内容。本次不收费。",
    "failed_write": "该技能要求修改内容，但定时运行不能修改（只能读取）。本次不收费。",
    "failed_empty": "技能运行没有给出任何回答。本次不收费。",
    "stopped_early": "提前停止：运行过程中你的 AI 点数已用完。{summary}",
    "answer_below": "技能的回答如下。",
    "posted_in": "已发布到 {where}。此费用仅你可见。{cost}",
    "a_chat": "一个聊天",
    "usage": "AI 用量：{credits} 点数。",
    "usage_at_least": "AI 用量：至少 {credits} 点数。",
    "not_measured": "本次运行的 AI 用量未能统计。",
}

_AR = {
    "no_credits": (
        "لم يتم التشغيل: لم يتبق لديك رصيد ذكاء اصطناعي هذا الشهر. سيعمل مجددًا في موعده التالي "
        "عند عودة رصيدك."
    ),
    "monthly_limit": (
        "لم يتم التشغيل: بلغ Genos AI حده الشهري. سيعمل مجددًا في موعده التالي بعد إعادة تعيين الحد."
    ),
    "demo_limit": (
        "لم يتم التشغيل: بلغ الذكاء الاصطناعي في النسخة التجريبية حده لهذا اليوم. أنشئ حسابًا "
        "مجانيًا لمواصلة استخدام Genos AI."
    ),
    "unavailable": "لم يتم التشغيل: الذكاء الاصطناعي غير متاح الآن. سيعمل مجددًا في موعده التالي.",
    "failed_run": "لم يكتمل تشغيل المهارة، لذا لا يوجد ما يُبلَّغ عنه. لن تُحتسب تكلفته.",
    "failed_write": (
        "طلبت المهارة تغيير شيء ما، وهذا غير مسموح في التشغيل المجدول (القراءة فقط). "
        "لن تُحتسب تكلفته."
    ),
    "failed_empty": "لم يُنتج تشغيل المهارة أي إجابة. لن تُحتسب تكلفته.",
    "stopped_early": "توقف مبكرًا: نفد رصيد الذكاء الاصطناعي أثناء التشغيل. {summary}",
    "answer_below": "إجابة المهارة أدناه.",
    "posted_in": "نُشر في {where}. أنت وحدك ترى هذه التكلفة. {cost}",
    "a_chat": "محادثة",
    "usage": "استخدام الذكاء الاصطناعي: {credits} من الرصيد.",
    "usage_at_least": "استخدام الذكاء الاصطناعي: {credits} من الرصيد على الأقل.",
    "not_measured": "لم يُقَس استخدام الذكاء الاصطناعي لهذا التشغيل.",
}

_HI = {
    "no_credits": (
        "नहीं चलाया गया: इस महीने आपके AI क्रेडिट खत्म हो गए हैं। क्रेडिट वापस आने पर यह अपने अगले समय पर फिर चलेगा।"
    ),
    "monthly_limit": (
        "नहीं चलाया गया: Genos AI अपनी मासिक सीमा पर पहुँच गया है। सीमा रीसेट होने पर यह अपने अगले समय पर फिर चलेगा।"
    ),
    "demo_limit": (
        "नहीं चलाया गया: डेमो का AI आज की सीमा पर पहुँच गया है। Genos AI का उपयोग जारी रखने के लिए मुफ़्त खाता बनाएँ।"
    ),
    "unavailable": "नहीं चलाया गया: AI अभी उपलब्ध नहीं है। यह अपने अगले समय पर फिर चलेगा।",
    "failed_run": "स्किल का रन पूरा नहीं हुआ, इसलिए रिपोर्ट करने को कुछ नहीं है। इसका शुल्क नहीं लगेगा।",
    "failed_write": (
        "स्किल ने कुछ बदलने को कहा, जो निर्धारित रन नहीं कर सकता (वह सिर्फ़ पढ़ता है)। इसका शुल्क नहीं लगेगा।"
    ),
    "failed_empty": "स्किल के रन ने कोई जवाब नहीं दिया। इसका शुल्क नहीं लगेगा।",
    "stopped_early": "बीच में रुक गया: रन के दौरान आपके AI क्रेडिट खत्म हो गए। {summary}",
    "answer_below": "स्किल का जवाब नीचे है।",
    "posted_in": "{where} में पोस्ट किया गया। यह लागत सिर्फ़ आपको दिखती है। {cost}",
    "a_chat": "एक चैट",
    "usage": "AI उपयोग: {credits} क्रेडिट।",
    "usage_at_least": "AI उपयोग: कम से कम {credits} क्रेडिट।",
    "not_measured": "इस रन का AI उपयोग मापा नहीं गया।",
}

_BY_LOCALE = {"en": _EN, "ja": _JA, "es": _ES, "fr": _FR, "zh": _ZH, "ar": _AR, "hi": _HI}


def words(locale: str | None) -> dict[str, str]:
    """The lines of one language; English for none or an unknown one."""
    return _BY_LOCALE.get(normalize_locale(locale) or DEFAULT_LOCALE, _EN)


def owner_locale(user_id: Any) -> str:
    """The app language of a schedule's owner."""
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    language = CustomUser.objects.filter(pk=user_id).values_list("language", flat=True).first()
    return normalize_locale(language) or DEFAULT_LOCALE
