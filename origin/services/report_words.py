"""The words of the built-in scheduled reports (MIP-3936), in the app's seven UI languages.

A report is written in its schedule owner's language (`User.language`), also when it is posted in a
chat; English when there is none. Only the report's own words are here: names, titles and messages
are what people wrote.

Each row is one line in the order of `LOCALES`. A row whose key ends in `_one` is the form for
`n == 1`; a language that needs none has None there. Arabic counts are written "label: {n}", which
is right for any number.
"""

# fmt: off
# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from origin.services import dashboard_strings, schedule_strings

LOCALES = ("en", "ja", "es", "fr", "zh", "ar", "hi")

_ROWS: dict[str, tuple[str | None, ...]] = {
    # ── shared ───────────────────────────────────────────────────────────────────────────────
    "untitled": ("untitled", "無題", "sin título", "sans titre", "无标题", "بلا عنوان", "बिना शीर्षक"),
    "untitled_cap": ("Untitled", "無題", "Sin título", "Sans titre", "无标题", "بلا عنوان", "बिना शीर्षक"),
    "someone": ("someone", "誰か", "alguien", "quelqu'un", "某人", "شخص ما", "कोई"),
    "system": ("system", "システム", "el sistema", "le système", "系统", "النظام", "सिस्टम"),
    "nobody_yet": ("nobody yet", "担当者なし", "nadie todavía", "personne pour l'instant", "暂无负责人", "لا أحد بعد", "अभी कोई नहीं"),
    "a_chat": ("a chat", "チャット", "un chat", "une discussion", "一个聊天", "محادثة", "एक चैट"),
    "a_task": ("a task", "タスク", "una tarea", "une tâche", "一个任务", "مهمة", "एक टास्क"),
    "a_note": ("a note", "ノート", "una nota", "une note", "一条笔记", "ملاحظة", "एक नोट"),
    "list_join": (", ", "、", ", ", ", ", "，", "، ", ", "),
    "by": ("{what} by {who}", "{what}({who})", "{what} ({who})", "{what} ({who})", "{what}（{who}）", "{what} ({who})", "{what} ({who})"),
    "more_times": ("{said} (+{n} more)", "{said}(ほか{n}件)", "{said} (+{n} más)", "{said} (+{n} autres)", "{said}（另有 {n} 项）", "{said} (+{n} أخرى)", "{said} (+{n} और)"),
    "more_overdue tasks": ("and {n} more overdue tasks", "ほか締切超過{n}件", "y {n} tareas vencidas más", "et {n} autres tâches en retard", "另有 {n} 个逾期任务", "ومهام متأخرة أخرى: {n}", "और {n} अतिदेय टास्क"),
    "more_tasks due today": ("and {n} more tasks due today", "ほか本日締切{n}件", "y {n} tareas más que vencen hoy", "et {n} autres tâches à rendre aujourd'hui", "另有 {n} 个今天到期的任务", "ومهام أخرى تستحق اليوم: {n}", "और {n} आज देय टास्क"),
    "more_changed items": ("and {n} more changed items", "ほか変更{n}件", "y {n} elementos modificados más", "et {n} autres éléments modifiés", "另有 {n} 项更改", "وعناصر متغيرة أخرى: {n}", "और {n} बदले हुए आइटम"),
    "more_handed-over tasks": ("and {n} more handed-over tasks", "ほか引き継いだタスク{n}件", "y {n} tareas delegadas más", "et {n} autres tâches confiées", "另有 {n} 个已交给他人的任务", "ومهام مسندة إلى آخرين: {n}", "और {n} सौंपे गए टास्क"),
    "more_to-dos": ("and {n} more to-dos", "ほかTo-Do {n}件", "y {n} pendientes más", "et {n} autres choses à faire", "另有 {n} 个待办", "ومهام شخصية أخرى: {n}", "और {n} टू-डू"),
    "more_changed tasks": ("and {n} more changed tasks", "ほか変更タスク{n}件", "y {n} tareas modificadas más", "et {n} autres tâches modifiées", "另有 {n} 个更改过的任务", "ومهام متغيرة أخرى: {n}", "और {n} बदले हुए टास्क"),
    "more_tasks": ("and {n} more tasks", "ほかタスク{n}件", "y {n} tareas más", "et {n} autres tâches", "另有 {n} 个任务", "ومهام أخرى: {n}", "और {n} टास्क"),
    "more_projects": ("and {n} more projects", "ほかプロジェクト{n}件", "y {n} proyectos más", "et {n} autres projets", "另有 {n} 个项目", "ومشاريع أخرى: {n}", "और {n} प्रोजेक्ट"),
    "more_people": ("and {n} more people", "ほか{n}人", "y {n} personas más", "et {n} autres personnes", "另有 {n} 人", "وأشخاص آخرون: {n}", "और {n} लोग"),
    "more_chats": ("and {n} more chats", "ほかチャット{n}件", "y {n} chats más", "et {n} autres discussions", "另有 {n} 个聊天", "ومحادثات أخرى: {n}", "और {n} चैट"),
    "span_days": ("{n} days", "{n}日間", "{n} días", "{n} jours", "{n} 天", "{n} يومًا", "{n} दिन"),
    "span_hour": ("1 hour", "1時間", "1 hora", "1 heure", "1 小时", "ساعة واحدة", "1 घंटा"),
    "span_hours": ("{n} hours", "{n}時間", "{n} horas", "{n} heures", "{n} 小时", "{n} ساعة", "{n} घंटे"),
    "status_count": ("{n} {status}", "{status} {n}件", "{status}: {n}", "{status} : {n}", "{status} {n}", "{status}: {n}", "{status}: {n}"),
    "tasks_total": ("{n} tasks", "タスク{n}件", "{n} tareas", "{n} tâches", "{n} 个任务", "المهام: {n}", "{n} टास्क"),
    "tasks_total_one": ("{n} task", None, "{n} tarea", "{n} tâche", None, None, None),
    "unchanged": ("{n} unchanged since your last report.", "前回のレポートから変化なし{n}件。", "Sin cambios desde tu último informe: {n}.", "Inchangés depuis votre dernier rapport : {n}.", "自上次报告以来无变化：{n}。", "بلا تغيير منذ تقريرك الأخير: {n}.", "पिछली रिपोर्ट से बिना बदलाव: {n}।"),
    "quieted": ("{n} quieted by you.", "非表示にした項目{n}件。", "Silenciados por ti: {n}.", "Mis en sourdine par vous : {n}.", "你已静音：{n}。", "أسكتَّها: {n}.", "आपने शांत किए: {n}।"),
    "from_date": ("{text} (from {date})", "{text}({date}から)", "{text} (del {date})", "{text} (du {date})", "{text}（来自 {date}）", "{text} (من {date})", "{text} ({date} से)"),
    "summary_left_credits": (
        "The AI summary was left out: you have no AI credits left this month.",
        "今月のAIクレジットがないため、AI要約は省略しました。",
        "Se omitió el resumen de IA: no te quedan créditos de IA este mes.",
        "Le résumé IA a été omis : il ne vous reste plus de crédits IA ce mois-ci.",
        "未生成 AI 摘要：你本月的 AI 点数已用完。",
        "حُذف ملخص الذكاء الاصطناعي: لم يتبق لديك رصيد هذا الشهر.",
        "AI सारांश छोड़ दिया गया: इस महीने आपके AI क्रेडिट खत्म हो गए हैं।",
    ),
    "summary_left_limit": (
        "The AI summary was left out: Genos AI has reached its monthly limit.",
        "Genos AIが月間の上限に達したため、AI要約は省略しました。",
        "Se omitió el resumen de IA: Genos AI ha alcanzado su límite mensual.",
        "Le résumé IA a été omis : Genos AI a atteint sa limite mensuelle.",
        "未生成 AI 摘要：Genos AI 已达到月度上限。",
        "حُذف ملخص الذكاء الاصطناعي: بلغ Genos AI حده الشهري.",
        "AI सारांश छोड़ दिया गया: Genos AI अपनी मासिक सीमा पर पहुँच गया है।",
    ),
    "notes_left_credits": (
        "AI notes were left out: you have no AI credits left this month.",
        "今月のAIクレジットがないため、AIのメモは省略しました。",
        "Se omitieron las notas de IA: no te quedan créditos de IA este mes.",
        "Les notes IA ont été omises : il ne vous reste plus de crédits IA ce mois-ci.",
        "未生成 AI 备注：你本月的 AI 点数已用完。",
        "حُذفت ملاحظات الذكاء الاصطناعي: لم يتبق لديك رصيد هذا الشهر.",
        "AI टिप्पणियाँ छोड़ दी गईं: इस महीने आपके AI क्रेडिट खत्म हो गए हैं।",
    ),
    "notes_left_limit": (
        "AI notes were left out: Genos AI has reached its monthly limit.",
        "Genos AIが月間の上限に達したため、AIのメモは省略しました。",
        "Se omitieron las notas de IA: Genos AI ha alcanzado su límite mensual.",
        "Les notes IA ont été omises : Genos AI a atteint sa limite mensuelle.",
        "未生成 AI 备注：Genos AI 已达到月度上限。",
        "حُذفت ملاحظات الذكاء الاصطناعي: بلغ Genos AI حده الشهري.",
        "AI टिप्पणियाँ छोड़ दी गईं: Genos AI अपनी मासिक सीमा पर पहुँच गया है।",
    ),
    # ── statuses, priorities, efforts, fields ────────────────────────────────────────────────
    "status_Open": ("Open", "Open", "Abierta", "Ouvert", "待处理", "مفتوحة", "ओपन"),
    "status_WIP": ("WIP", "WIP", "En progreso", "En cours", "进行中", "قيد التنفيذ", "प्रगति पर"),
    "status_Blocked": ("Blocked", "Blocked", "Bloqueada", "Bloqué", "已阻塞", "محظورة", "अवरुद्ध"),
    "status_Pending": ("Pending", "Pending", "Pendiente", "En attente", "搁置", "معلّقة", "लंबित"),
    "status_Closed": ("Closed", "Closed", "Completada", "Terminé", "已完成", "مكتملة", "पूरा"),
    "status_Rejected": ("Rejected", "Rejected", "Rechazada", "Rejeté", "已拒绝", "مرفوضة", "अस्वीकृत"),
    "status_Deleted": ("Deleted", "Deleted", "Eliminada", "Supprimé", "已删除", "محذوفة", "हटाया गया"),
    "priority_Minimal": ("Minimal", "最低", "Mínima", "Minimale", "最低", "دنيا", "न्यूनतम"),
    "priority_Low": ("Low", "低", "Baja", "Basse", "低", "منخفضة", "कम"),
    "priority_Normal": ("Normal", "通常", "Normal", "Normale", "普通", "عادية", "सामान्य"),
    "priority_High": ("High", "高", "Alta", "Haute", "高", "عالية", "उच्च"),
    "priority_Critical": ("Critical", "緊急", "Crítica", "Critique", "紧急", "حرجة", "अत्यावश्यक"),
    "effort_Minimal": ("Minimal", "最小", "Mínimo", "Minimal", "极小", "أدنى", "न्यूनतम"),
    "effort_Low": ("Low", "小", "Bajo", "Faible", "小", "منخفض", "कम"),
    "effort_Moderate": ("Moderate", "中", "Moderado", "Modéré", "中等", "متوسط", "मध्यम"),
    "effort_High": ("High", "大", "Alto", "Élevé", "大", "مرتفع", "अधिक"),
    "effort_Extensive": ("Extensive", "特大", "Muy alto", "Très élevé", "极大", "كبير جدًا", "बहुत अधिक"),
    "field_title": ("title", "タイトル", "título", "titre", "标题", "العنوان", "शीर्षक"),
    "field_status": ("status", "ステータス", "estado", "statut", "状态", "الحالة", "स्थिति"),
    "field_priority": ("priority", "優先度", "prioridad", "priorité", "优先级", "الأولوية", "प्राथमिकता"),
    "field_effort": ("effort", "工数", "esfuerzo", "effort", "工作量", "الجهد", "प्रयास"),
    "field_assignee": ("assignee", "担当者", "responsable", "responsable", "负责人", "المكلّف", "असाइनी"),
    "field_reporter": ("reporter", "報告者", "informante", "rapporteur", "报告人", "المبلّغ", "रिपोर्टर"),
    "field_due_date": ("due date", "締切", "fecha límite", "échéance", "截止日期", "تاريخ الاستحقاق", "नियत तारीख"),
    "field_start_date": ("start date", "開始日", "fecha de inicio", "date de début", "开始日期", "تاريخ البدء", "शुरू होने की तारीख"),
    "field_milestone": ("milestone", "マイルストーン", "hito", "jalon", "里程碑", "المعلم", "माइलस्टोन"),
    "field_sprint": ("sprint", "スプリント", "sprint", "sprint", "冲刺", "السبرنت", "स्प्रिंट"),
    # ── what happened ────────────────────────────────────────────────────────────────────────
    "ev_comment": ("commented", "コメント", "comentario", "commentaire", "评论", "تعليق", "टिप्पणी"),
    "ev_reply": ("replied", "返信", "respuesta", "réponse", "回复", "رد", "जवाब"),
    "ev_assigned_to_you": ("assigned this to you", "あなたに割り当て", "te asignaron esto", "assigné à vous", "分配给了你", "أُسندت إليك", "आपको सौंपा गया"),
    "ev_assignee_changed": ("changed the assignee", "担当者を変更", "cambio de responsable", "responsable modifié", "更改了负责人", "تغيير المكلّف", "असाइनी बदला"),
    "ev_created": ("created it", "作成", "creado", "créé", "已创建", "إنشاء", "बनाया गया"),
    "ev_description_edited": ("edited the description", "説明を編集", "descripción editada", "description modifiée", "编辑了描述", "تعديل الوصف", "विवरण संपादित"),
    "ev_pr_linked": ("linked a PR", "PRをリンク", "PR vinculado", "PR liée", "关联了 PR", "ربط طلب دمج (PR)", "PR लिंक किया"),
    "ev_pr_linked_title": ("linked a PR: {title}", "PRをリンク: {title}", "PR vinculado: {title}", "PR liée : {title}", "关联了 PR：{title}", "ربط طلب دمج (PR): {title}", "PR लिंक किया: {title}"),
    "ev_pr_commented": ("commented on the PR", "PRにコメント", "comentario en el PR", "commentaire sur la PR", "评论了 PR", "تعليق على طلب الدمج (PR)", "PR पर टिप्पणी"),
    "ev_pr_unlinked": ("unlinked a PR", "PRのリンクを解除", "PR desvinculado", "PR déliée", "取消关联了 PR", "إزالة ربط طلب دمج (PR)", "PR का लिंक हटाया"),
    "ev_custom_field_changed": ("changed a custom field", "カスタムフィールドを変更", "campo personalizado cambiado", "champ personnalisé modifié", "更改了自定义字段", "تغيير حقل مخصص", "कस्टम फ़ील्ड बदला"),
    "ev_field_changed": ("{field}: {old} → {new}", "{field}: {old} → {new}", "{field}: {old} → {new}", "{field} : {old} → {new}", "{field}：{old} → {new}", "{field}: {old} ← {new}", "{field}: {old} → {new}"),
    "ev_field_edited": ("changed the {field}", "{field}を変更", "cambio de {field}", "{field} modifié", "更改了{field}", "تغيير {field}", "{field} बदला"),
    "ev_note_edited": ("edited the note", "ノートを編集", "nota editada", "note modifiée", "编辑了笔记", "تعديل الملاحظة", "नोट संपादित"),
    "ev_note_restored": ("restored an earlier version", "以前のバージョンに復元", "versión anterior restaurada", "version antérieure restaurée", "恢复了早期版本", "استعادة إصدار سابق", "पिछला संस्करण बहाल"),
    "ev_other": ("made a change", "変更", "cambio", "modification", "更改", "تغيير", "बदलाव"),
    # ── why a task is listed ─────────────────────────────────────────────────────────────────
    "r_overdue": ("overdue by {n} days", "{n}日超過", "vencida hace {n} días", "en retard de {n} jours", "逾期 {n} 天", "متأخرة (أيام: {n})", "{n} दिन से अतिदेय"),
    "r_overdue_one": ("overdue by {n} day", None, "vencida hace {n} día", "en retard de {n} jour", None, None, None),
    "r_due_today": ("due today", "本日が締切", "vence hoy", "à rendre aujourd'hui", "今天到期", "تستحق اليوم", "आज देय"),
    "r_due_tomorrow": ("due tomorrow", "明日が締切", "vence mañana", "à rendre demain", "明天到期", "تستحق غدًا", "कल देय"),
    "r_blocked": ("currently Blocked: clear what blocks it first", "ブロック中: 先にブロック要因を解消", "bloqueada: resuelve primero lo que la bloquea", "bloquée : levez d'abord ce qui la bloque", "已阻塞：先解决阻塞原因", "محظورة: عالج أولًا ما يعطّلها", "अवरुद्ध: पहले जो रोक रहा है उसे हटाएँ"),
    "r_priority": ("priority {priority}", "優先度 {priority}", "prioridad {priority}", "priorité {priority}", "优先级 {priority}", "الأولوية {priority}", "प्राथमिकता {priority}"),
    "r_people": ("{n} other people involved", "他に{n}人が関与", "{n} personas más involucradas", "{n} autres personnes impliquées", "另有 {n} 人参与", "أشخاص آخرون مشاركون: {n}", "{n} और लोग शामिल"),
    "r_people_one": ("{n} other person involved", None, "{n} persona más involucrada", "{n} autre personne impliquée", None, None, None),
    "r_comments": ("{n} comments", "コメント{n}件", "{n} comentarios", "{n} commentaires", "{n} 条评论", "التعليقات: {n}", "{n} टिप्पणियाँ"),
    "r_comments_one": ("{n} comment", None, "{n} comentario", "{n} commentaire", None, None, "{n} टिप्पणी"),
    "r_changes": ("{n} changes", "変更{n}件", "{n} cambios", "{n} modifications", "{n} 项更改", "التغييرات: {n}", "{n} बदलाव"),
    "r_changes_one": ("{n} change", None, "{n} cambio", "{n} modification", None, None, None),
    "r_and": (" and ", "と", " y ", " et ", "和", " و", " और "),
    "r_activity": ("{parts} from others since {time}", "{time}以降、他の人から{parts}", "{parts} de otras personas desde {time}", "{parts} d'autres personnes depuis {time}", "自 {time} 起他人的{parts}", "{parts} من آخرين منذ {time}", "{time} से दूसरों की ओर से {parts}"),
    "r_from_others": ("{n} from others", "他の人から{n}件", "{n} de otras personas", "{n} d'autres personnes", "来自他人 {n} 项", "من آخرين: {n}", "दूसरों से {n}"),
    "r_mine": ("{n} of yours", "自分の操作{n}件", "{n} tuyos", "{n} de vous", "你自己的 {n} 项", "من عندك: {n}", "आपके अपने {n}"),
    "r_chat": ("{n} in chat", "チャット{n}件", "{n} en el chat", "{n} dans le chat", "聊天中 {n} 项", "في الدردشة: {n}", "चैट में {n}"),
    "r_notes": ("{n} note edits", "ノート編集{n}件", "ediciones de notas: {n}", "modifications de notes : {n}", "笔记编辑 {n} 次", "تعديلات الملاحظات: {n}", "नोट संपादन {n}"),
    "r_prs": ("{n} PR events", "PRイベント{n}件", "eventos de PR: {n}", "événements de PR : {n}", "PR 事件 {n} 个", "أحداث PR: {n}", "PR घटनाएँ {n}"),
    "r_days": ("{n} of the last 7 days", "直近7日のうち{n}日", "en {n} de los últimos 7 días", "sur {n} des 7 derniers jours", "最近 7 天中的 {n} 天", "في {n} من آخر 7 أيام", "पिछले 7 में से {n} दिन"),
    "r_rising": ("rising", "増加中", "en aumento", "en hausse", "上升", "في ازدياد", "बढ़ रहा है"),
    "r_cooling": ("cooling down", "落ち着きつつある", "a la baja", "en baisse", "趋缓", "في تراجع", "घट रहा है"),
    # ── what to do today ─────────────────────────────────────────────────────────────────────
    "today_title": ("What to do today, {date}", "今日やること({date})", "Qué hacer hoy, {date}", "À faire aujourd'hui, {date}", "今天要做什么（{date}）", "ما يجب فعله اليوم، {date}", "आज क्या करें, {date}"),
    "h_start_with": ("Start with", "まず着手", "Empieza por", "Commencez par", "从这些开始", "ابدأ بـ", "इनसे शुरू करें"),
    "h_overdue": ("Overdue", "締切超過", "Vencidas", "En retard", "已逾期", "متأخرة", "अतिदेय"),
    "h_due_today": ("Due today", "本日締切", "Vencen hoy", "À rendre aujourd'hui", "今天到期", "تستحق اليوم", "आज देय"),
    "h_todos_today": ("To-dos for today", "今日のTo-Do", "Pendientes de hoy", "Choses à faire aujourd'hui", "今天的待办", "مهام اليوم الشخصية", "आज के टू-डू"),
    "h_todos_earlier": ("To-dos left over from earlier", "以前からの未完了To-Do", "Pendientes atrasados", "Choses à faire en retard", "之前遗留的待办", "مهام شخصية متبقية من قبل", "पहले के बचे टू-डू"),
    "h_calendar": ("On your calendar", "カレンダーの予定", "En tu calendario", "Dans votre agenda", "你的日历", "في تقويمك", "आपके कैलेंडर में"),
    "h_waiting_on_you": ("Waiting on you", "あなたの対応待ち", "Esperando por ti", "En attente de vous", "等待你处理", "بانتظارك", "आपका इंतज़ार"),
    "h_changed_hours": ("Changed in the last {n} hours", "直近{n}時間の変更", "Cambios en las últimas {n} horas", "Modifié au cours des {n} dernières heures", "最近 {n} 小时的更改", "تغييرات آخر {n} ساعة", "पिछले {n} घंटों के बदलाव"),
    "h_waiting_on_others": ("You are waiting on others", "他の人の対応待ち", "Esperas a otras personas", "Vous attendez les autres", "你在等待他人", "أنت بانتظار آخرين", "आप दूसरों का इंतज़ार कर रहे हैं"),
    "h_gone_quiet": ("Gone quiet", "動きがない", "Sin actividad", "Sans activité", "长期没有动静", "خاملة", "शांत पड़े"),
    "task_word": ("Task", "タスク", "Tarea", "Tâche", "任务", "مهمة", "टास्क"),
    "days_late": ("{n} days late", "{n}日超過", "{n} días de retraso", "{n} jours de retard", "逾期 {n} 天", "التأخير (أيام): {n}", "{n} दिन देर"),
    "days_late_one": ("{n} day late", None, "{n} día de retraso", "{n} jour de retard", None, None, None),
    "due_in": ("due in {n} days", "締切まで{n}日", "vence en {n} días", "à rendre dans {n} jours", "{n} 天后到期", "تستحق بعد (أيام): {n}", "{n} दिन में देय"),
    "due_in_one": ("due in {n} day", None, "vence en {n} día", "à rendre dans {n} jour", None, None, None),
    "mentioned_in": ("{who} mentioned you in {where}", "{who}さんが{where}であなたをメンション", "{who} te mencionó en {where}", "{who} vous a mentionné dans {where}", "{who} 在 {where} 中提到了你", "أشار {who} إليك في {where}", "{who} ने {where} में आपका उल्लेख किया"),
    "mentioned": ("{who} mentioned you", "{who}さんがあなたをメンション", "{who} te mencionó", "{who} vous a mentionné", "{who} 提到了你", "أشار {who} إليك", "{who} ने आपका उल्लेख किया"),
    "with_quote": ("{line}: {text}", "{line}: {text}", "{line}: {text}", "{line} : {text}", "{line}：{text}", "{line}: {text}", "{line}: {text}"),
    "change_note": ("Note · {title}", "ノート · {title}", "Nota · {title}", "Note · {title}", "笔记 · {title}", "ملاحظة · {title}", "नोट · {title}"),
    "change_thread": ("Thread in {title}", "{title}のスレッド", "Hilo en {title}", "Fil dans {title}", "{title} 中的会话", "سلسلة في {title}", "{title} में थ्रेड"),
    "waiting_for": ("waiting for {names}", "{names}の完了待ち", "esperando {names}", "en attente de {names}", "等待 {names}", "بانتظار {names}", "{names} का इंतज़ार"),
    "with_person": ("with {name}", "担当: {name}", "la lleva {name}", "confiée à {name}", "由 {name} 负责", "لدى {name}", "{name} के पास"),
    "untouched": ("untouched for {n} days", "{n}日間更新なし", "sin tocar desde hace {n} días", "sans changement depuis {n} jours", "{n} 天未更新", "بلا تحديث (أيام): {n}", "{n} दिन से अछूता"),
    "request": ("Request", "リクエスト", "Solicitud", "Demande", "请求", "طلب", "अनुरोध"),
    "request_from": ("{kind} from {who}", "{who}さんからの{kind}", "{kind} de {who}", "{kind} de {who}", "来自 {who} 的{kind}", "{kind} من {who}", "{who} की ओर से {kind}"),
    "req_join_team_request": ("join_team_request", "チーム参加リクエスト", "Solicitud para unirse al equipo", "Demande pour rejoindre l'équipe", "加入团队请求", "طلب انضمام إلى الفريق", "टीम में शामिल होने का अनुरोध"),
    "req_join_project_request": ("join_project_request", "プロジェクト参加リクエスト", "Solicitud para unirse al proyecto", "Demande pour rejoindre le projet", "加入项目请求", "طلب انضمام إلى المشروع", "प्रोजेक्ट में शामिल होने का अनुरोध"),
    "req_join_gm_request": ("join_gm_request", "グループチャット参加リクエスト", "Solicitud para unirse al chat de grupo", "Demande pour rejoindre la discussion de groupe", "加入群聊请求", "طلب انضمام إلى المحادثة الجماعية", "ग्रुप चैट में शामिल होने का अनुरोध"),
    "req_note_access_request": ("note_access_request", "ノートのアクセスリクエスト", "Solicitud de acceso a una nota", "Demande d'accès à une note", "笔记访问请求", "طلب الوصول إلى ملاحظة", "नोट एक्सेस का अनुरोध"),
    "req_team_ownership_claim": ("team_ownership_claim", "チーム所有権の申請", "Reclamación de propiedad del equipo", "Demande de propriété de l'équipe", "团队所有权申请", "مطالبة بملكية الفريق", "टीम स्वामित्व का दावा"),
    "req_team_connection_request": ("team_connection_request", "チーム接続リクエスト", "Solicitud de conexión entre equipos", "Demande de connexion entre équipes", "团队连接请求", "طلب ربط الفرق", "टीम कनेक्शन अनुरोध"),
    "req_external_share_offer": ("external_share_offer", "外部共有の招待", "Oferta de uso compartido externo", "Proposition de partage externe", "外部共享邀请", "عرض مشاركة خارجية", "बाहरी साझाकरण का प्रस्ताव"),
    "there_may_be_more": ("There may be more: open Genos to see them all.", "ほかにもある可能性があります。Genosを開くとすべて確認できます。", "Puede haber más: abre Genos para verlo todo.", "Il y en a peut-être d'autres : ouvrez Genos pour tout voir.", "可能还有更多：打开 Genos 查看全部。", "قد يوجد المزيد: افتح Genos لرؤية الكل.", "और भी हो सकते हैं: सब देखने के लिए Genos खोलें।"),
    "cal_no_access": ("Not shown: Calendar access has not been granted (Settings → Integrations).", "非表示: カレンダーへのアクセスが許可されていません(設定 → 連携)。", "No se muestra: no se ha concedido acceso al calendario (Ajustes → Integraciones).", "Non affiché : l'accès à l'agenda n'a pas été accordé (Paramètres → Intégrations).", "未显示：尚未授予日历访问权限（设置 → 集成）。", "غير معروض: لم يُمنح الوصول إلى التقويم (الإعدادات ← التكاملات).", "नहीं दिखाया गया: कैलेंडर एक्सेस नहीं दिया गया है (सेटिंग्स → इंटीग्रेशन)।"),
    "cal_unreadable": ("Not shown: the calendar could not be read right now.", "非表示: 現在カレンダーを読み込めません。", "No se muestra: ahora mismo no se pudo leer el calendario.", "Non affiché : l'agenda n'a pas pu être lu pour le moment.", "未显示：目前无法读取日历。", "غير معروض: تعذرت قراءة التقويم الآن.", "नहीं दिखाया गया: अभी कैलेंडर पढ़ा नहीं जा सका।"),
    "all_day": ("All day", "終日", "Todo el día", "Toute la journée", "全天", "طوال اليوم", "पूरे दिन"),
    "busy": ("Busy", "予定あり", "Ocupado", "Occupé", "忙碌", "مشغول", "व्यस्त"),
    "n_overdue": ("{n} overdue", "締切超過{n}件", "vencidas: {n}", "en retard : {n}", "逾期 {n}", "متأخرة: {n}", "अतिदेय: {n}"),
    "n_due_today": ("{n} due today", "本日締切{n}件", "vencen hoy: {n}", "à rendre aujourd'hui : {n}", "今天到期 {n}", "تستحق اليوم: {n}", "आज देय: {n}"),
    "n_waiting": ("{n} waiting on you", "対応待ち{n}件", "esperando por ti: {n}", "en attente de vous : {n}", "等待你处理 {n}", "بانتظارك: {n}", "आपका इंतज़ार: {n}"),
    "nothing_due": ("Nothing is overdue, due today or waiting on you.", "締切超過、本日締切、対応待ちはありません。", "No hay nada vencido, que venza hoy ni esperando por ti.", "Rien n'est en retard, à rendre aujourd'hui ou en attente de vous.", "没有逾期、今天到期或等待你处理的事项。", "لا يوجد ما هو متأخر أو مستحق اليوم أو بانتظارك.", "कुछ भी अतिदेय, आज देय या आपके इंतज़ार में नहीं है।"),
    "full_stop": (".", "。", ".", ".", "。", ".", "।"),
    # ── what is left ─────────────────────────────────────────────────────────────────────────
    "left_title": ("What is left from the {window}, {date}", "{window}の残り({date})", "Lo que queda de {window}, {date}", "Ce qui reste : {window}, {date}", "{window}遗留事项（{date}）", "ما تبقّى من {window}، {date}", "{window} का बचा काम, {date}"),
    "window_day": ("last day", "直近1日", "el último día", "le dernier jour", "最近 1 天", "اليوم الأخير", "पिछला दिन"),
    "window_days": ("last {n} days", "直近{n}日間", "los últimos {n} días", "les {n} derniers jours", "最近 {n} 天", "آخر {n} يومًا", "पिछले {n} दिन"),
    "h_still_open": ("Still open from last time", "引き続き未完了", "Siguen abiertas", "Toujours ouvertes", "仍未完成", "ما زالت مفتوحة", "अब भी खुले"),
    "h_closed_after": ("Closed after your work", "作業後に完了", "Cerradas tras tu trabajo", "Fermées après votre travail", "你处理后已关闭", "أُغلقت بعد عملك", "आपके काम के बाद बंद हुए"),
    "h_todos_left": ("To-dos left unfinished", "未完了のTo-Do", "Pendientes sin terminar", "Choses à faire non terminées", "未完成的待办", "مهام شخصية لم تكتمل", "अधूरे टू-डू"),
    "f_open": ("{n} tasks still open", "未完了タスク{n}件", "{n} tareas aún abiertas", "{n} tâches encore ouvertes", "{n} 个任务仍未完成", "مهام ما زالت مفتوحة: {n}", "{n} टास्क अब भी खुले"),
    "f_open_one": ("{n} task still open", None, "{n} tarea aún abierta", "{n} tâche encore ouverte", None, None, None),
    "f_closed": ("{n} tasks closed", "完了タスク{n}件", "{n} tareas cerradas", "{n} tâches fermées", "{n} 个任务已关闭", "مهام أُغلقت: {n}", "{n} टास्क बंद"),
    "f_closed_one": ("{n} task closed", None, "{n} tarea cerrada", "{n} tâche fermée", None, None, None),
    "f_todos_left": ("{n} to-dos left", "残りのTo-Do {n}件", "{n} pendientes", "{n} choses à faire restantes", "剩余 {n} 个待办", "مهام شخصية متبقية: {n}", "{n} टू-डू बाकी"),
    "f_todos_left_one": ("{n} to-do left", None, "{n} pendiente", "{n} chose à faire restante", None, None, None),
    "left_summary": ("{facts} from the {window}.", "{window}: {facts}。", "De {window}: {facts}.", "Sur {window} : {facts}.", "{window}：{facts}。", "من {window}: {facts}.", "{window}: {facts}।"),
    "left_nothing": ("Nothing saved in Genos for the {window}.", "{window}の記録はGenosにありません。", "No hay nada guardado en Genos sobre {window}.", "Rien d'enregistré dans Genos pour {window}.", "Genos 中没有{window}的记录。", "لا يوجد ما هو محفوظ في Genos عن {window}.", "{window} के लिए Genos में कुछ सहेजा नहीं है।"),
    # ── what you did ─────────────────────────────────────────────────────────────────────────
    "did_title": ("What you did {day}, {date}", "{day}の活動({date})", "Lo que hiciste {day}, {date}", "Ce que vous avez fait {day}, {date}", "你{day}做了什么（{date}）", "ما أنجزته {day}، {date}", "आपने {day} क्या किया, {date}"),
    "day_today": ("today", "今日", "hoy", "aujourd'hui", "今天", "اليوم", "आज"),
    "day_yesterday": ("yesterday", "昨日", "ayer", "hier", "昨天", "أمس", "कल"),
    "h_tasks": ("Tasks", "タスク", "Tareas", "Tâches", "任务", "المهام", "टास्क"),
    "h_notes": ("Notes", "ノート", "Notas", "Notes", "笔记", "الملاحظات", "नोट"),
    "h_todos_done": ("To-dos finished", "完了したTo-Do", "Pendientes terminados", "Choses à faire terminées", "已完成的待办", "مهام شخصية منجزة", "पूरे किए टू-डू"),
    "h_messages": ("Messages sent", "送信したメッセージ", "Mensajes enviados", "Messages envoyés", "已发送的消息", "الرسائل المرسلة", "भेजे गए संदेश"),
    "h_looked_at": ("Looked at with your AI app", "AIアプリで参照したもの", "Consultado con tu app de IA", "Consulté avec votre application IA", "用你的 AI 应用查看过", "اطّلعت عليه عبر تطبيق الذكاء الاصطناعي", "आपके AI ऐप से देखा गया"),
    "your_ai_app": ("your AI app", "AIアプリ", "tu app de IA", "votre application IA", "你的 AI 应用", "تطبيق الذكاء الاصطناعي", "आपका AI ऐप"),
    "looked_changed": ("{title}: changed by {app} at {at}", "{title}: {at}に{app}が変更", "{title}: modificado con {app} a las {at}", "{title} : modifié par {app} à {at}", "{title}：{at} 由 {app} 更改", "{title}: عدّله {app} الساعة {at}", "{title}: {at} बजे {app} ने बदला"),
    "looked_opened": ("{title}: opened by {app} at {at}", "{title}: {at}に{app}が参照", "{title}: abierto con {app} a las {at}", "{title} : ouvert par {app} à {at}", "{title}：{at} 由 {app} 打开", "{title}: فتحه {app} الساعة {at}", "{title}: {at} बजे {app} ने खोला"),
    "untitled_note": ("Untitled note", "無題のノート", "Nota sin título", "Note sans titre", "无标题笔记", "ملاحظة بلا عنوان", "बिना शीर्षक का नोट"),
    "chat_messages": ("{title}: {n} messages", "{title}: メッセージ{n}件", "{title}: {n} mensajes", "{title} : {n} messages", "{title}：{n} 条消息", "{title}: الرسائل: {n}", "{title}: {n} संदेश"),
    "chat_messages_one": ("{title}: {n} message", None, "{title}: {n} mensaje", "{title} : {n} message", None, None, None),
    "and_earlier": ("{text}; and {n} earlier", "{text}; ほか以前の{n}件", "{text}; y {n} anteriores", "{text} ; et {n} plus tôt", "{text}；另有更早的 {n} 项", "{text}؛ وأخرى أقدم: {n}", "{text}; और {n} पहले के"),
    "f_items": ("{n} items", "{n}項目", "{n} elementos", "{n} éléments", "{n} 项", "العناصر: {n}", "{n} आइटम"),
    "f_items_one": ("{n} item", None, "{n} elemento", "{n} élément", None, None, None),
    "f_comments": ("{n} comments", "コメント{n}件", "{n} comentarios", "{n} commentaires", "{n} 条评论", "التعليقات: {n}", "{n} टिप्पणियाँ"),
    "f_comments_one": ("{n} comment", None, "{n} comentario", "{n} commentaire", None, None, "{n} टिप्पणी"),
    "f_todos_done": ("{n} to-dos finished", "完了To-Do {n}件", "{n} pendientes terminados", "{n} choses à faire terminées", "完成 {n} 个待办", "مهام شخصية منجزة: {n}", "{n} टू-डू पूरे"),
    "f_todos_done_one": ("{n} to-do finished", None, "{n} pendiente terminado", "{n} chose à faire terminée", None, None, None),
    "f_messages": ("{n} messages sent", "送信{n}件", "{n} mensajes enviados", "{n} messages envoyés", "发送 {n} 条消息", "رسائل مرسلة: {n}", "{n} संदेश भेजे"),
    "f_messages_one": ("{n} message sent", None, "{n} mensaje enviado", "{n} message envoyé", None, None, None),
    "f_looked": ("{n} items looked at with your AI app", "AIアプリで参照{n}件", "{n} elementos consultados con tu app de IA", "{n} éléments consultés avec votre application IA", "用 AI 应用查看 {n} 项", "عناصر اطّلعت عليها عبر تطبيق الذكاء الاصطناعي: {n}", "AI ऐप से {n} आइटम देखे"),
    "f_looked_one": ("{n} item looked at with your AI app", None, "{n} elemento consultado con tu app de IA", "{n} élément consulté avec votre application IA", None, None, None),
    "did_nothing": ("Nothing saved in Genos for {day} yet.", "{day}の記録はまだGenosにありません。", "Aún no hay nada guardado en Genos sobre {day}.", "Rien d'enregistré dans Genos pour {day} pour l'instant.", "Genos 中还没有{day}的记录。", "لا يوجد بعد ما هو محفوظ في Genos عن {day}.", "{day} के लिए Genos में अभी कुछ सहेजा नहीं है।"),
    "facts_summary": ("{facts}.", "{facts}。", "{facts}.", "{facts}.", "{facts}。", "{facts}.", "{facts}।"),
    # ── milestone and project updates ────────────────────────────────────────────────────────
    "milestone_word": ("Milestone", "マイルストーン", "Hito", "Jalon", "里程碑", "المعلم", "माइलस्टोन"),
    "project_word": ("Project", "プロジェクト", "Proyecto", "Projet", "项目", "المشروع", "प्रोजेक्ट"),
    "milestone_title": ("Milestone: {title}", "マイルストーン: {title}", "Hito: {title}", "Jalon : {title}", "里程碑：{title}", "المعلم: {title}", "माइलस्टोन: {title}"),
    "project_title": ("Project: {name}", "プロジェクト: {name}", "Proyecto: {name}", "Projet : {name}", "项目：{name}", "المشروع: {name}", "प्रोजेक्ट: {name}"),
    "h_waiting_on_blockers": ("Waiting on blockers", "ブロック解消待ち", "Esperando bloqueos", "En attente de déblocage", "等待阻塞解除", "بانتظار إزالة العوائق", "रुकावट हटने का इंतज़ार"),
    "h_ready": ("Ready to start", "着手可能", "Listas para empezar", "Prêtes à démarrer", "可以开始", "جاهزة للبدء", "शुरू करने को तैयार"),
    "h_changed_span": ("Changed in the last {span}", "直近{span}の変更", "Cambios en este periodo: {span}", "Modifié sur la période : {span}", "最近 {span}的更改", "تغييرات خلال آخر {span}", "पिछले {span} के बदलाव"),
    "h_stands": ("Where it stands", "現在の状況", "Estado actual", "Où ça en est", "当前进展", "الوضع الحالي", "मौजूदा स्थिति"),
    "due_on": ("Due {date}", "締切 {date}", "Vence el {date}", "Échéance : {date}", "截止 {date}", "تاريخ الاستحقاق {date}", "नियत तारीख {date}"),
    "milestone_summary": ("{changed} changed in the last {span}; {total} in all.", "直近{span}で{changed}を変更。全{total}件。", "Cambios en {span}: {changed}; {total} en total.", "Modifiées sur {span} : {changed} ; {total} au total.", "最近 {span}内更改了 {changed}；共 {total} 个。", "تغيّرت خلال آخر {span}: {changed}؛ الإجمالي {total}.", "पिछले {span} में बदले: {changed}; कुल {total}।"),
    "h_blocked": ("Blocked", "ブロック中", "Bloqueadas", "Bloquées", "已阻塞", "محظورة", "अवरुद्ध"),
    "h_slipped": ("Slipped", "遅延", "Retrasadas", "Décalées", "延期", "تأخرت", "पिछड़े"),
    "h_done": ("Done", "完了", "Terminadas", "Terminées", "已完成", "منجزة", "पूरे"),
    "h_moved": ("Moved", "進展", "Con avances", "Ont avancé", "有进展", "تقدّمت", "आगे बढ़े"),
    "due_moved": ("due date moved {old} → {new} by {who}", "締切を{old} → {new}に変更({who})", "fecha límite movida {old} → {new} ({who})", "échéance déplacée {old} → {new} ({who})", "截止日期从 {old} 改为 {new}（{who}）", "نُقل تاريخ الاستحقاق {old} ← {new} ({who})", "नियत तारीख {old} → {new} की गई ({who})"),
    "went_overdue": ("went overdue", "締切超過になった", "ha vencido", "est passée en retard", "已逾期", "أصبحت متأخرة", "अतिदेय हो गया"),
    "newly_blocked": ("newly blocked", "新たにブロック中", "bloqueada recientemente", "nouvellement bloquée", "新阻塞", "حُظرت حديثًا", "हाल ही में अवरुद्ध"),
    "blocked_word": ("blocked", "ブロック中", "bloqueada", "bloquée", "已阻塞", "محظورة", "अवरुद्ध"),
    "waiting_on": ("{said}, waiting on {names}", "{said}、{names}待ち", "{said}, esperando {names}", "{said}, en attente de {names}", "{said}，等待 {names}", "{said}، بانتظار {names}", "{said}, {names} का इंतज़ार"),
    "p_done": ("{n} done", "完了{n}件", "terminadas: {n}", "terminées : {n}", "完成 {n}", "منجزة: {n}", "पूरे: {n}"),
    "p_moved": ("{n} moved", "進展{n}件", "con avances: {n}", "ont avancé : {n}", "有进展 {n}", "تقدّمت: {n}", "आगे बढ़े: {n}"),
    "p_slipped": ("{n} slipped", "遅延{n}件", "retrasadas: {n}", "décalées : {n}", "延期 {n}", "تأخرت: {n}", "पिछड़े: {n}"),
    "p_blocked": ("{n} blocked", "ブロック中{n}件", "bloqueadas: {n}", "bloquées : {n}", "阻塞 {n}", "محظورة: {n}", "अवरुद्ध: {n}"),
    "project_summary": ("{counts} in the last {span}.", "直近{span}: {counts}。", "En {span}: {counts}.", "Sur {span} : {counts}.", "最近 {span}：{counts}。", "خلال آخر {span}: {counts}.", "पिछले {span} में: {counts}।"),
    "project_nothing": ("Nothing moved in the last {span}.", "直近{span}で進展はありません。", "Sin movimiento en {span}.", "Aucun mouvement sur {span}.", "最近 {span}没有进展。", "لم يتقدم شيء خلال آخر {span}.", "पिछले {span} में कुछ आगे नहीं बढ़ा।"),
    # ── team activity and group chats ────────────────────────────────────────────────────────
    "team_title": ("Team activity", "チームの活動", "Actividad del equipo", "Activité de l'équipe", "团队动态", "نشاط الفريق", "टीम गतिविधि"),
    "h_projects": ("Projects", "プロジェクト", "Proyectos", "Projets", "项目", "المشاريع", "प्रोजेक्ट"),
    "h_new_members": ("New on the team", "新しいメンバー", "Nuevas en el equipo", "Nouveaux dans l'équipe", "团队新成员", "جدد في الفريق", "टीम में नए"),
    "h_top": ("Top contributors", "貢献の多いメンバー", "Principales colaboradores", "Principaux contributeurs", "贡献最多", "أبرز المساهمين", "शीर्ष योगदानकर्ता"),
    "n_closed": ("{n} closed", "完了{n}件", "cerradas: {n}", "fermées : {n}", "关闭 {n}", "أُغلقت: {n}", "बंद: {n}"),
    "n_new": ("{n} new", "新規{n}件", "nuevas: {n}", "nouvelles : {n}", "新增 {n}", "جديدة: {n}", "नए: {n}"),
    "new_member": ("A new member", "新しいメンバー", "Una persona nueva", "Un nouveau membre", "一位新成员", "عضو جديد", "एक नया सदस्य"),
    "someone_cap": ("Someone", "誰か", "Alguien", "Quelqu'un", "某人", "شخص ما", "कोई"),
    "new_tasks": ("{n} new tasks", "新規タスク{n}件", "{n} tareas nuevas", "{n} nouvelles tâches", "{n} 个新任务", "مهام جديدة: {n}", "{n} नए टास्क"),
    "new_tasks_one": ("{n} new task", None, "{n} tarea nueva", "{n} nouvelle tâche", None, None, None),
    "joined": ("{n} joined", "参加{n}人", "incorporaciones: {n}", "arrivées : {n}", "加入 {n} 人", "انضموا: {n}", "शामिल हुए: {n}"),
    "team_summary": ("{bits} in the last {span}.", "直近{span}: {bits}。", "En {span}: {bits}.", "Sur {span} : {bits}.", "最近 {span}：{bits}。", "خلال آخر {span}: {bits}.", "पिछले {span} में: {bits}।"),
    "team_nothing": ("Nothing to report for the last {span}.", "直近{span}で報告することはありません。", "Nada que informar en {span}.", "Rien à signaler sur {span}.", "最近 {span}没有可报告的内容。", "لا شيء للإبلاغ عنه خلال آخر {span}.", "पिछले {span} में रिपोर्ट करने को कुछ नहीं।"),
    "chats_title": ("Group chat catch-up", "グループチャットのまとめ", "Resumen de chats de grupo", "Point sur les discussions de groupe", "群聊速览", "متابعة المحادثات الجماعية", "ग्रुप चैट का हाल"),
    "h_chats": ("Busy group chats", "活発なグループチャット", "Chats de grupo activos", "Discussions de groupe actives", "活跃的群聊", "محادثات جماعية نشطة", "सक्रिय ग्रुप चैट"),
    "chat_row": ("{title}: {n} messages from {people}", "{title}: {people}から{n}件のメッセージ", "{title}: {n} mensajes de {people}", "{title} : {n} messages de {people}", "{title}：{people}发送了 {n} 条消息", "{title}: الرسائل: {n} من {people}", "{title}: {people} के {n} संदेश"),
    "people": ("{n} people", "{n}人", "{n} personas", "{n} personnes", "{n} 人", "أشخاص: {n}", "{n} लोगों"),
    "people_one": ("{n} person", None, "{n} persona", "{n} personne", None, None, "{n} व्यक्ति"),
    "busy_chats": ("{n} busy group chats", "活発なグループチャット{n}件", "{n} chats de grupo activos", "{n} discussions de groupe actives", "{n} 个活跃群聊", "محادثات جماعية نشطة: {n}", "{n} सक्रिय ग्रुप चैट"),
    "busy_chats_one": ("{n} busy group chat", None, "{n} chat de grupo activo", "{n} discussion de groupe active", None, None, None),
    "chats_summary": ("{chats} in the last {span}.", "直近{span}: {chats}。", "En {span}: {chats}.", "Sur {span} : {chats}.", "最近 {span}：{chats}。", "خلال آخر {span}: {chats}.", "पिछले {span} में: {chats}।"),
    "chats_nothing": ("No group chat was busy in the last {span}.", "直近{span}で活発なグループチャットはありません。", "Ningún chat de grupo tuvo actividad en {span}.", "Aucune discussion de groupe active sur {span}.", "最近 {span}没有活跃的群聊。", "لم تنشط أي محادثة جماعية خلال آخر {span}.", "पिछले {span} में कोई ग्रुप चैट सक्रिय नहीं रही।"),
    # ── a dashboard's report ─────────────────────────────────────────────────────────────────
    "dash_milestone": ("Milestone dashboard: {name}", "マイルストーンのダッシュボード: {name}", "Panel del hito: {name}", "Tableau de bord du jalon : {name}", "里程碑看板：{name}", "لوحة المعلم: {name}", "माइलस्टोन डैशबोर्ड: {name}"),
    "dash_project": ("Project dashboard: {name}", "プロジェクトのダッシュボード: {name}", "Panel del proyecto: {name}", "Tableau de bord du projet : {name}", "项目看板：{name}", "لوحة المشروع: {name}", "प्रोजेक्ट डैशबोर्ड: {name}"),
    "dash_mine": ("My progress", "自分の進捗", "Mi progreso", "Ma progression", "我的进展", "تقدمي", "मेरी प्रगति"),
    "dash_days": ("Last {n} days, as of {date}", "直近{n}日間({date}時点)", "Últimos {n} días, a fecha de {date}", "{n} derniers jours, au {date}", "最近 {n} 天（截至 {date}）", "آخر {n} يومًا، حتى {date}", "पिछले {n} दिन, {date} तक"),
    "as_of": ("As of {date}", "{date}時点", "A fecha de {date}", "Au {date}", "截至 {date}", "حتى {date}", "{date} तक"),
    "h_numbers": ("Numbers", "数値", "Cifras", "Chiffres", "数据", "الأرقام", "आँकड़े"),
    "h_recently_closed": ("Recently closed", "最近の完了", "Cerradas hace poco", "Fermées récemment", "最近关闭", "أُغلقت مؤخرًا", "हाल में बंद"),
    "number": ("{value} {label}", "{label}: {value}", "{label}: {value}", "{label} : {value}", "{label}：{value}", "{label}: {value}", "{label}: {value}"),
    "st_tasks": ("tasks", "タスク", "tareas", "tâches", "任务", "المهام", "टास्क"),
    "st_closed": ("closed", "完了", "cerradas", "fermées", "已关闭", "مغلقة", "बंद"),
    "st_overdue": ("overdue", "締切超過", "vencidas", "en retard", "逾期", "متأخرة", "अतिदेय"),
    "st_due": ("due", "締切", "vence", "échéance", "截止", "الاستحقاق", "नियत तारीख"),
    "st_created": ("created", "作成", "creadas", "créées", "新建", "أُنشئت", "बनाए गए"),
    "st_net": ("net", "差引", "neto", "solde", "净增", "الصافي", "शुद्ध"),
    "st_closed this week": ("closed this week", "今週の完了", "cerradas esta semana", "fermées cette semaine", "本周关闭", "أُغلقت هذا الأسبوع", "इस हफ़्ते बंद"),
    "st_closed this month": ("closed this month", "今月の完了", "cerradas este mes", "fermées ce mois-ci", "本月关闭", "أُغلقت هذا الشهر", "इस महीने बंद"),
    "st_closed this quarter": ("closed this quarter", "今四半期の完了", "cerradas este trimestre", "fermées ce trimestre", "本季度关闭", "أُغلقت هذا الربع", "इस तिमाही बंद"),
    "st_closed this year": ("closed this year", "今年の完了", "cerradas este año", "fermées cette année", "今年关闭", "أُغلقت هذا العام", "इस साल बंद"),
    "dash_quarter": ("{quarter}, as of {date}", "{quarter}({date}時点)", "{quarter}, a fecha de {date}", "{quarter}, au {date}", "{quarter}（截至 {date}）", "{quarter}، حتى {date}", "{quarter}, {date} तक"),
    "h_milestones_finished": ("Milestones finished", "完了したマイルストーン", "Hitos terminados", "Jalons terminés", "已完成的里程碑", "المعالم المكتملة", "पूरे माइलस्टोन"),
    "h_large_finished": ("Large tasks finished", "完了した大きなタスク", "Tareas grandes terminadas", "Grandes tâches terminées", "已完成的大型任务", "المهام الكبيرة المنجزة", "पूरे किए गए बड़े टास्क"),
    "h_not_finished": ("Due, not finished", "締切が来て未完了", "Con fecha límite, sin terminar", "À échéance, non terminé", "到期但未完成", "مستحقة ولم تكتمل", "देय, पूरे नहीं"),
    "st_milestones finished": ("milestones finished", "完了マイルストーン", "hitos terminados", "jalons terminés", "完成的里程碑", "المعالم المكتملة", "पूरे माइलस्टोन"),
    "st_large tasks finished": ("large tasks finished", "完了した大きなタスク", "tareas grandes terminadas", "grandes tâches terminées", "完成的大型任务", "المهام الكبيرة المنجزة", "पूरे किए गए बड़े टास्क"),
    "st_closed last quarter": ("closed last quarter", "前四半期の完了", "cerradas el trimestre pasado", "fermées le trimestre dernier", "上季度关闭", "أُغلقت الربع الماضي", "पिछली तिमाही बंद"),
    "dash_page": ("Dashboard page", "ダッシュボードのページ", "Página del panel", "Page du tableau de bord", "看板页面", "صفحة لوحة المعلومات", "डैशबोर्ड पेज"),
    "dash_open": ("Open the dashboard page", "ダッシュボードのページを開く", "Abrir la página del panel", "Ouvrir la page du tableau de bord", "打开看板页面", "افتح صفحة لوحة المعلومات", "डैशबोर्ड पेज खोलें"),
    # ── tidy check (MIP-4097) ────────────────────────────────
    "tidy_title": ("Tidy check: {name}", "整理チェック: {name}", "Revisión de orden: {name}", "Contrôle de rangement : {name}", "整理检查：{name}", "فحص الترتيب: {name}", "सफ़ाई जाँच: {name}"),
    "tidy_mark_kept": ("Marked as the same work as {other}. This task is kept.", "{other} と同じ作業としてまとめました。このタスクを残します。", "Marcada como el mismo trabajo que {other}. Esta tarea se conserva.", "Marquée comme le même travail que {other}. Cette tâche est conservée.", "已标记为与 {other} 是同一项工作。保留本任务。", "عُلِّمت على أنها العمل نفسه في {other}. هذه المهمة هي الباقية.", "{other} जैसा ही काम चिह्नित किया गया। यह टास्क रखा गया है।"),
    "tidy_mark_rejected": ("Marked as the same work as {other}, which is kept.", "{other} と同じ作業としてまとめました。{other} を残します。", "Marcada como el mismo trabajo que {other}, que es la que se conserva.", "Marquée comme le même travail que {other}, qui est conservée.", "已标记为与 {other} 是同一项工作，保留该任务。", "عُلِّمت على أنها العمل نفسه في {other}، وهي المهمة الباقية.", "{other} जैसा ही काम चिह्नित किया गया, जिसे रखा गया है।"),
    "tidy_mark_linked": ("The same work as {other}. Linked only: neither task changes.", "{other} と同じ作業です。リンクのみで、どちらのタスクも変わりません。", "El mismo trabajo que {other}. Solo se enlazan: ninguna de las dos cambia.", "Le même travail que {other}. Simple lien : aucune des deux tâches ne change.", "与 {other} 是同一项工作。仅建立链接，两个任务都不变。", "العمل نفسه في {other}. ربط فقط: لا تتغير أي من المهمتين.", "{other} जैसा ही काम। सिर्फ़ लिंक किया गया: कोई भी टास्क नहीं बदलता।"),
    "tidy_title_all": ("Tidy check", "整理チェック", "Revisión de orden", "Contrôle de rangement", "整理检查", "فحص الترتيب", "सफ़ाई जाँच"),
    "tidy_none": ("Nothing to tidy.", "整理するものはありません。", "Nada que ordenar.", "Rien à ranger.", "没有需要整理的内容。", "لا شيء يحتاج إلى ترتيب.", "ठीक करने को कुछ नहीं है।"),
    "tidy_unread": ("Older tasks not checked: {n}.", "古いタスク{n}件は確認していません。", "Tareas antiguas sin revisar: {n}.", "Tâches anciennes non vérifiées : {n}.", "未检查的较早任务：{n}。", "مهام أقدم لم تُفحص: {n}.", "पुराने टास्क जो नहीं जाँचे गए: {n}।"),
    "card_title": ("How this project is managed", "このプロジェクトの管理状況", "Cómo se gestiona este proyecto", "Comment ce projet est géré", "本项目的管理情况", "كيف يُدار هذا المشروع", "यह प्रोजेक्ट कैसे सँभाला जा रहा है"),
    "card_new": ("New tasks in the last 7 days: {n}", "直近7日間の新しいタスク: {n}件", "Tareas nuevas en los últimos 7 días: {n}", "Nouvelles tâches des 7 derniers jours : {n}", "最近 7 天的新任务：{n}", "المهام الجديدة في آخر 7 أيام: {n}", "पिछले 7 दिनों के नए टास्क: {n}"),
    "card_closed": ("Closed in the last 7 days: {n}", "直近7日間に完了: {n}件", "Completadas en los últimos 7 días: {n}", "Terminées ces 7 derniers jours : {n}", "最近 7 天完成：{n}", "المنجزة في آخر 7 أيام: {n}", "पिछले 7 दिनों में पूरे हुए: {n}"),
    "card_placed": ("New tasks with a parent or milestone: {n} of {total}", "親タスクかマイルストーンがある新しいタスク: {total}件中{n}件", "Tareas nuevas con tarea superior o hito: {n} de {total}", "Nouvelles tâches avec parent ou jalon : {n} sur {total}", "有父任务或里程碑的新任务：{total} 个中有 {n} 个", "المهام الجديدة التي لها مهمة أم أو معلم: {n} من {total}", "पैरेंट या माइलस्टोन वाले नए टास्क: {total} में से {n}"),
    "h_card_ai": ("Made by AI apps", "AIアプリが作成", "Creadas por apps de IA", "Créées par des applis d'IA", "由 AI 应用创建", "أنشأتها تطبيقات الذكاء الاصطناعي", "AI ऐप्स ने बनाए"),
    "h_card_people": ("Made by people", "人が作成", "Creadas por personas", "Créées par des personnes", "由成员创建", "أنشأها الأعضاء", "लोगों ने बनाए"),
    "h_card_auto": ("Made automatically", "自動で作成", "Creadas automáticamente", "Créées automatiquement", "自动创建", "أُنشئت تلقائيًا", "अपने-आप बने"),
    "h_card_closed": ("Closed", "完了", "Completadas", "Terminées", "已完成", "المنجزة", "पूरे हुए"),
    "h_card_no_place": ("No parent or milestone", "親タスクもマイルストーンもなし", "Sin tarea superior ni hito", "Sans parent ni jalon", "没有父任务或里程碑", "بلا مهمة أم أو معلم", "बिना पैरेंट या माइलस्टोन"),
    "h_card_placed": ("With a parent or milestone", "親タスクかマイルストーンあり", "Con tarea superior o hito", "Avec parent ou jalon", "有父任务或里程碑", "لها مهمة أم أو معلم", "पैरेंट या माइलस्टोन वाले"),
    "tidy_total": ("{n} things to decide. Start anywhere; the rest waits.", "判断することが{n}件あります。どれからでも大丈夫です。残りは後で構いません。", "{n} cosas por decidir. Empieza por cualquiera; el resto puede esperar.", "{n} décisions à prendre. Commencez où vous voulez ; le reste peut attendre.", "有 {n} 件事需要决定。从哪一件开始都行，其余的可以等。", "أمور تنتظر قرارك: {n}. ابدأ من أيّها شئت، والباقي يمكنه الانتظار.", "{n} बातें तय करनी हैं। कहीं से भी शुरू करें; बाकी इंतज़ार कर सकती हैं।"),
    "tidy_total_one": ("1 thing to decide.", "判断することが1件あります。", "1 cosa por decidir.", "1 décision à prendre.", "有 1 件事需要决定。", "أمر واحد ينتظر قرارك.", "1 बात तय करनी है।"),
    "h_tidy_under_finished": ("Their parent is finished. Are these done too?", "親が終了しています。これらも完了ですか？", "Su tarea superior ya terminó. ¿Estas también?", "Leur élément parent est terminé. Le sont-elles aussi ?", "上级已经结束。这些也做完了吗？", "انتهى العنصر الأعلى. هل انتهت هذه أيضًا؟", "इनका पैरेंट पूरा हो चुका है। क्या ये भी पूरे हैं?"),
    "h_tidy_still_needed": ("Nothing has happened for a long time. Still needed?", "長い間動きがありません。まだ必要ですか？", "Hace mucho que no pasa nada. ¿Aún hacen falta?", "Rien ne bouge depuis longtemps. Toujours utiles ?", "很久没有动静了。还需要吗？", "لا جديد منذ وقت طويل. أما زالت مطلوبة؟", "काफ़ी समय से कुछ नहीं हुआ। क्या ये अब भी चाहिए?"),
    "h_tidy_in_progress": ("Marked in progress, but quiet. Is someone still on it?", "WIPのまま動きがありません。まだ誰か対応していますか？", "Marcadas en progreso, pero sin movimiento. ¿Alguien sigue con ellas?", "Marquées en cours, mais sans activité. Quelqu'un s'en occupe encore ?", "标记为进行中，却没有动静。还有人在做吗？", "معلَّمة «قيد التنفيذ» لكنها هادئة. هل ما زال أحد يعمل عليها؟", "प्रगति पर बताए गए हैं, पर कोई हलचल नहीं। क्या कोई अब भी इन पर काम कर रहा है?"),
    "h_tidy_nothing_blocks": ("Marked Blocked, but nothing blocks them. Can they start?", "Blockedですが、ブロックしているものがありません。始められますか？", "Marcadas como bloqueadas, pero nada las bloquea. ¿Pueden empezar?", "Marquées bloquées, mais rien ne les bloque. Peuvent-elles commencer ?", "标记为已阻塞，但没有任何阻塞。可以开始了吗？", "معلَّمة «محظورة» ولا شيء يحظرها. هل يمكن أن تبدأ؟", "अवरुद्ध बताए गए हैं, पर कुछ भी इन्हें नहीं रोक रहा। क्या ये शुरू हो सकते हैं?"),
    "h_tidy_still_waits": ("Open, but they wait for another task. Mark them Blocked?", "Openですが、ほかのタスクを待っています。Blockedにしますか？", "Abiertas, pero esperan otra tarea. ¿Marcarlas como bloqueadas?", "Ouvertes, mais elles attendent une autre tâche. Les marquer bloquées ?", "状态为待处理，但在等另一个任务。标记为已阻塞吗？", "مفتوحة لكنها تنتظر مهمة أخرى. هل نعلّمها «محظورة»؟", "ओपन हैं, पर किसी और टास्क का इंतज़ार है। इन्हें अवरुद्ध करें?"),
    "h_tidy_all_done": ("All their sub-tasks are finished. Is the parent done?", "下のタスクはすべて終わっています。親も完了ですか？", "Todas sus subtareas están terminadas. ¿Está lista la principal?", "Toutes leurs sous-tâches sont terminées. La tâche parente l'est-elle ?", "子任务都做完了。父任务也完成了吗？", "كل مهامها الفرعية منتهية. هل انتهت المهمة الأم؟", "इनके सभी सब-टास्क पूरे हो चुके हैं। क्या पैरेंट भी पूरा है?"),
    "h_tidy_due_after_milestone": ("Due after their milestone ends. Which date moves?", "締切がマイルストーンの終了より後です。どちらの日付を動かしますか？", "Vencen después de que acabe su hito. ¿Qué fecha se mueve?", "Leur échéance dépasse la fin du jalon. Quelle date déplacer ?", "截止日期晚于里程碑结束。改哪个日期？", "تستحق بعد انتهاء معلمها. أيّ التاريخين ننقل؟", "देय तारीख माइलस्टोन खत्म होने के बाद है। कौन सी तारीख बदलें?"),
    "h_tidy_dates": ("These dates cannot both be true. Which one moves?", "日付が矛盾しています。どちらを動かしますか？", "Estas fechas no pueden ser ciertas a la vez. ¿Cuál se mueve?", "Ces dates sont incompatibles. Laquelle déplacer ?", "这两个日期互相矛盾。改哪一个？", "لا يمكن أن يصحّ التاريخان معًا. أيّهما ننقل؟", "ये दोनों तारीखें एक साथ सही नहीं हो सकतीं। कौन सी बदलें?"),
    "h_tidy_same": ("Same work twice?", "同じ作業が重複していませんか？", "¿El mismo trabajo dos veces?", "Le même travail deux fois ?", "同一项工作建了两次？", "هل هو العمل نفسه مرتين؟", "एक ही काम दो बार?"),
    "h_tidy_no_place": ("Not part of any parent or milestone. Where do they belong?", "親タスクにもマイルストーンにも入っていません。どこに置きますか？", "Sin tarea superior ni hito. ¿Dónde van?", "Sans tâche parente ni jalon. Où les ranger ?", "不属于任何父任务或里程碑。它们该放哪里？", "لا تتبع أي مهمة أم أو معلم. أين مكانها؟", "किसी पैरेंट या माइलस्टोन में नहीं हैं। इन्हें कहाँ रखें?"),
    "tidy_under_finished": ("{now}, inside “{other}”, which is closed", "{now}のまま、終了した「{other}」の中にあります", "{now}, dentro de «{other}», que está completada", "{now}, dans « {other} », qui est terminé", "{now}，位于已结束的“{other}”之下", "{now}، ضمن «{other}» المكتملة", "{now}, “{other}” के अंदर, जो पूरा हो चुका है"),
    "tidy_under_rejected": ("{now}, inside “{other}”, which was rejected", "{now}のまま、却下された「{other}」の中にあります", "{now}, dentro de «{other}», que fue rechazada", "{now}, dans « {other} », qui a été rejeté", "{now}，位于已拒绝的“{other}”之下", "{now}، ضمن «{other}» المرفوضة", "{now}, “{other}” के अंदर, जिसे अस्वीकार किया गया"),
    "tidy_quiet": ("No change for {n} days", "{n}日間動きがありません", "Sin cambios desde hace {n} días", "Aucun changement depuis {n} jours", "{n} 天没有变化", "بلا تغيير منذ {n} يومًا", "{n} दिनों से कोई बदलाव नहीं"),
    "tidy_quiet_one": ("No change for 1 day", "1日間動きがありません", "Sin cambios desde hace 1 día", "Aucun changement depuis 1 jour", "1 天没有变化", "بلا تغيير منذ يوم واحد", "1 दिन से कोई बदलाव नहीं"),
    "tidy_nothing_blocks": ("No open task is in its way", "ブロックしている未完了のタスクはありません", "Ninguna tarea abierta la frena", "Aucune tâche ouverte ne la retient", "没有未完成的任务挡着它", "لا توجد مهمة مفتوحة تعترضها", "कोई खुला टास्क इसके रास्ते में नहीं है"),
    "tidy_still_waits": ("Waits for {other}", "{other} の完了を待っています", "Espera a {other}", "En attente de {other}", "在等 {other}", "تنتظر {other}", "{other} का इंतज़ार है"),
    "tidy_all_done": ("{now}, but all {n} tasks under it are finished", "{now}のままですが、下のタスク{n}件はすべて終わっています", "{now}, pero sus {n} tareas están terminadas", "{now}, mais ses {n} tâches sont terminées", "{now}，但其下的 {n} 个任务都已完成", "{now}، لكن كل المهام التابعة لها منتهية ({n})", "{now}, पर इसके सभी {n} टास्क पूरे हो चुके हैं"),
    "tidy_all_done_one": ("{now}, but the one task under it is finished", "{now}のままですが、下のタスクは終わっています", "{now}, pero su única tarea está terminada", "{now}, mais sa seule tâche est terminée", "{now}，但其下唯一的任务已完成", "{now}، لكن المهمة الوحيدة التابعة لها منتهية", "{now}, पर इसके नीचे का एकमात्र टास्क पूरा हो चुका है"),
    "tidy_due_after_milestone": ("Due {due}. Its milestone “{other}” ends {other_due}", "締切は{due}。マイルストーン「{other}」は{other_due}に終わります", "Vence el {due}. Su hito «{other}» acaba el {other_due}", "Échéance : {due}. Son jalon « {other} » finit le {other_due}", "{due} 截止，而里程碑“{other}”{other_due} 结束", "تستحق في {due}، ومعلمها «{other}» ينتهي في {other_due}", "{due} को देय। इसका माइलस्टोन “{other}” {other_due} को खत्म होता है"),
    "tidy_due_before_start": ("Due {due}, but it starts {start}", "締切は{due}ですが、開始は{start}です", "Vence el {due}, pero empieza el {start}", "Échéance : {due}, mais commence le {start}", "{due} 截止，但 {start} 才开始", "تستحق في {due}، لكنها تبدأ في {start}", "{due} को देय, पर शुरू {start} को होता है"),
    "tidy_due_before_blocker": ("Due {due}, but it waits for {other}, due {other_due}", "締切は{due}ですが、待っている {other} の締切は{other_due}です", "Vence el {due}, pero espera a {other}, que vence el {other_due}", "Échéance : {due}, mais attend {other}, prévu le {other_due}", "{due} 截止，但它等的 {other} 要到 {other_due}", "تستحق في {due}، لكنها تنتظر {other} المستحقة في {other_due}", "{due} को देय, पर {other} का इंतज़ार है, जो {other_due} को देय है"),
    "tidy_same": ("Reads like {other}", "{other} と内容が似ています", "Se parece a {other}", "Ressemble à {other}", "内容像 {other}", "يشبه {other}", "{other} जैसा लगता है"),
    "tidy_same_closed": ("Reads like closed {other}", "完了済みの {other} と内容が似ています", "Se parece a {other}, ya completada", "Ressemble à {other}, déjà terminé", "内容像已完成的 {other}", "يشبه {other} المكتملة", "पूरे हो चुके {other} जैसा लगता है"),
    "tidy_no_place": ("{now}, with no parent or milestone", "{now}。親タスクもマイルストーンもありません", "{now}, sin tarea superior ni hito", "{now}, sans tâche parente ni jalon", "{now}，没有父任务或里程碑", "{now}، بلا مهمة أم ولا معلم", "{now}, न पैरेंट, न माइलस्टोन"),
    "tidy_no_place_fits": ("{now}. Its title reads like part of “{other}”", "{now}。タイトルから「{other}」の一部のようです", "{now}. Por el título parece parte de «{other}»", "{now}. D'après son titre, fait partie de « {other} »", "{now}。从标题看属于“{other}”", "{now}. يبدو من عنوانها أنها جزء من «{other}»", "{now}। शीर्षक से यह “{other}” का हिस्सा लगता है"),
    # ── delivery ─────────────────────────────────────────────────────────────────────────────
    "nothing_to_report": ("Nothing to report.", "報告することはありません。", "Nada que informar.", "Rien à signaler.", "没有可报告的内容。", "لا شيء للإبلاغ عنه.", "रिपोर्ट करने को कुछ नहीं।"),
    "genos_report": ("Genos report", "Genosレポート", "Informe de Genos", "Rapport Genos", "Genos 报告", "تقرير Genos", "Genos रिपोर्ट"),
    "stat_overdue": ("overdue", "締切超過", "vencidas", "en retard", "逾期", "متأخرة", "अतिदेय"),
    "stat_due_today": ("due today", "本日締切", "vencen hoy", "à rendre aujourd'hui", "今天到期", "تستحق اليوم", "आज देय"),
    "stat_waiting_on_you": ("waiting on you", "対応待ち", "esperando por ti", "en attente de vous", "等待你处理", "بانتظارك", "आपका इंतज़ार"),
    "stat_waiting_on_others": ("waiting on others", "他の人待ち", "esperando a otros", "en attente des autres", "等待他人", "بانتظار آخرين", "दूसरों का इंतज़ार"),
    "stat_gone_quiet": ("gone quiet", "動きなし", "sin actividad", "sans activité", "无动静", "خاملة", "शांत"),
    "stat_still_same": ("still same", "変化なし", "sin cambios", "inchangés", "无变化", "بلا تغيير", "बिना बदलाव"),
    "stat_quieted": ("quieted", "非表示", "silenciadas", "en sourdine", "已静音", "مكتومة", "शांत किए"),
    "stat_still_open": ("still open", "未完了", "aún abiertas", "encore ouvertes", "未完成", "ما زالت مفتوحة", "अब भी खुले"),
    "stat_closed": ("closed", "完了", "cerradas", "fermées", "已关闭", "مغلقة", "बंद"),
    "stat_todos_left": ("todos left", "残りのTo-Do", "pendientes", "choses à faire restantes", "剩余待办", "مهام شخصية متبقية", "बाकी टू-डू"),
    "stat_items": ("items", "項目", "elementos", "éléments", "项目数", "العناصر", "आइटम"),
    "stat_comments": ("comments", "コメント", "comentarios", "commentaires", "评论", "التعليقات", "टिप्पणियाँ"),
    "stat_todos_done": ("todos done", "完了To-Do", "pendientes terminados", "choses à faire terminées", "完成的待办", "مهام شخصية منجزة", "पूरे टू-डू"),
    "stat_messages": ("messages", "メッセージ", "mensajes", "messages", "消息", "الرسائل", "संदेश"),
    "stat_looked_at": ("looked at", "参照", "consultados", "consultés", "查看过", "اطّلعت عليها", "देखे गए"),
    "stat_changed": ("changed", "変更", "modificadas", "modifiées", "有更改", "تغيّرت", "बदले"),
    "stat_blocked": ("blocked", "ブロック中", "bloqueadas", "bloquées", "阻塞", "محظورة", "अवरुद्ध"),
    "stat_projects": ("projects", "プロジェクト", "proyectos", "projets", "项目", "المشاريع", "प्रोजेक्ट"),
    "stat_new_members": ("new members", "新メンバー", "nuevos miembros", "nouveaux membres", "新成员", "أعضاء جدد", "नए सदस्य"),
    "stat_chats": ("chats", "チャット", "chats", "discussions", "聊天", "المحادثات", "चैट"),
}


# Arabic counts 3 to 10 with a plural noun; these lines name a number of days or hours.
_AR_FEW = {
    "span_days": "{n} أيام",
    "span_hours": "{n} ساعات",
    "window_days": "آخر {n} أيام",
    "dash_days": "آخر {n} أيام، حتى {date}",
    "h_changed_hours": "تغييرات آخر {n} ساعات",
}


class Words:
    """The report words of one language. `w("key", n=...)` fills a row; `n == 1` uses the
    `_one` row where the language has one."""

    def __init__(self, locale: str | None = None) -> None:
        code = locale if locale in LOCALES else schedule_strings.DEFAULT_LOCALE
        self.locale = code
        self.english = code == "en"
        self._column = LOCALES.index(code)

    def has(self, key: str) -> bool:
        return key in _ROWS

    def __call__(self, key: str, /, **values: object) -> str:
        line = None
        if values.get("n") == 1 and (one := _ROWS.get(f"{key}_one")):
            line = one[self._column]
        elif self.locale == "ar" and key in _AR_FEW and 3 <= int(str(values["n"])) % 100 <= 10:
            line = _AR_FEW[key]
        return (line or _ROWS[key][self._column]).format(**values)

    def value(self, prefix: str, value: object) -> object:
        """A stored status, priority or effort in words; anything else as it is."""
        key = f"{prefix}_{value}"
        return self(key) if key in _ROWS else value


def owner(user_id: object) -> Words:
    """The words of a schedule owner's language."""
    return Words(schedule_strings.owner_locale(user_id))


def dashboard_head(dashboard: Mapping[str, Any], words: Words) -> tuple[str, str]:
    """A dashboard's title and date line. A built-in page's are said from what it holds; a skill's
    page has its own, kept as the skill wrote them."""
    title, subtitle = dashboard["title"], dashboard["subtitle"]
    if words.english:
        return title, subtitle
    kind, today = dashboard.get("kind"), dashboard.get("today")
    if kind == "skill":
        if subtitle == f"As of {today}":
            subtitle = words("as_of", date=today)
        return title, subtitle
    if kind == "mine":
        title = words("dash_mine")
    elif kind in ("milestone", "project") and dashboard.get("name"):
        title = words(f"dash_{kind}", name=dashboard["name"])
    if isinstance(quarter := dashboard.get("quarter"), dict):
        said = dashboard_strings.quarter(words.locale, quarter["year"], quarter["number"])
        return title, words("dash_quarter", quarter=said, date=today)
    return title, words("dash_days", n=dashboard.get("days"), date=today)


def dashboard_stat(dashboard: Mapping[str, Any], stat: Mapping[str, str], words: Words) -> str:
    """One of a dashboard's numbers with its name. A skill names its own numbers."""
    key = f"st_{stat['label']}"
    if not words.english and dashboard.get("kind") != "skill" and words.has(key):
        return words("number", value=stat["value"], label=words(key))
    return f"{stat['value']} {stat['label']}"
