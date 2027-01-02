"""The words of a notification's title, in the seven languages of the app (MIP-4128).

The server writes these titles, so it says them in the reader's language: a browser card, a Mac
card and an email in the account's, a phone in its own, English when unknown. Where the web app
has words for the same event they are the same words. What a person wrote (a name, a chat, a
team) goes in as it is.

`say` and `ai_app` give a `Words`: a string, in English until asked otherwise, that the channel
says again for its reader (`in_language`), as `message_words.Said` is for a file with no text.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

#: The order of the words in each entry below.
LANGUAGES = ("en", "ja", "es", "fr", "zh", "hi", "ar")
_WORDS: dict[str, tuple[str, ...]] = {
    # Who did it, when there is no name to give.
    # The subject of an email that covers more than one.
    "and_more": (
        "{title} (+{count} more)",
        "{title}（他{count}件）",
        "{title} (+{count} más)",
        "{title} (+{count} autres)",
        "{title}（另有 {count} 条）",
        "{title} (+{count} और)",
        "{title} (+{count} أخرى)",
    ),
    "someone": (
        "Someone",
        "誰か",
        "Alguien",
        "Quelqu'un",
        "某人",
        "कोई",
        "شخص ما",
    ),
    "your_ai_app": (
        "Your AI app",
        "あなたの AI アプリ",
        "Tu app de IA",
        "Votre application IA",
        "你的 AI 应用",
        "आपका एआई ऐप",
        "تطبيق الذكاء الاصطناعي الخاص بك",
    ),
    "team_editor": (
        "A team editor",
        "チームの編集者",
        "Un editor del equipo",
        "Un éditeur de l’équipe",
        "一位团队编辑者",
        "टीम के एक एडिटर",
        "أحد محرري الفريق",
    ),
    # A row of the Activity feed.
    "mentioned": (
        "{actor} mentioned you",
        "{actor} があなたをメンションしました",
        "{actor} te mencionó",
        "{actor} vous a mentionné",
        "{actor} 提到了你",
        "{actor} ने आपको मेंशन किया",
        "أشار {actor} إليك",
    ),
    "mentioned_hidden_task": (
        "{actor} mentioned you in a task you can't open",
        "{actor} が、あなたは開けないタスクであなたをメンションしました",
        "{actor} te mencionó en una tarea que no puedes abrir",
        "{actor} vous a mentionné dans une tâche que vous ne pouvez pas ouvrir",
        "{actor} 在一个你无法打开的任务中提到了你",
        "{actor} ने आपको एक ऐसे टास्क में मेंशन किया जिसे आप खोल नहीं सकते",
        "أشار {actor} إليك في مهمة لا يمكنك فتحها",
    ),
    "mentioned_hidden_note": (
        "{actor} mentioned you in a note you can't open",
        "{actor} が、あなたは開けないノートであなたをメンションしました",
        "{actor} te mencionó en una nota que no puedes abrir",
        "{actor} vous a mentionné dans une note que vous ne pouvez pas ouvrir",
        "{actor} 在一篇你无法打开的笔记中提到了你",
        "{actor} ने आपको एक ऐसे नोट में मेंशन किया जिसे आप खोल नहीं सकते",
        "أشار {actor} إليك في مذكرة لا يمكنك فتحها",
    ),
    "reacted": (
        "{actor} reacted {emoji}",
        "{actor} が {emoji} でリアクションしました",
        "{actor} reaccionó con {emoji}",
        "{actor} a réagi avec {emoji}",
        "{actor} 回应了 {emoji}",
        "{actor} ने {emoji} रिएक्शन दिया",
        "تفاعل {actor} بـ {emoji}",
    ),
    "closed_task": (
        "{actor} closed a task",
        "{actor} さんがタスクをクローズしました",
        "{actor} cerró una tarea",
        "{actor} a clôturé une tâche",
        "{actor} 关闭了一个任务",
        "{actor} ने एक टास्क बंद किया",
        "أغلق {actor} مهمة",
    ),
    "closed_task_genos": (
        "Genos closed a task",
        "Genos がタスクをクローズしました",
        "Genos cerró una tarea",
        "Genos a clôturé une tâche",
        "Genos 关闭了一个任务",
        "Genos ने एक टास्क बंद किया",
        "أغلق Genos مهمة",
    ),
    "commented": (
        "{actor} commented",
        "{actor} さんがコメントしました",
        "{actor} dejó un comentario",
        "{actor} a laissé un commentaire",
        "{actor} 留下了评论",
        "{actor} ने टिप्पणी की",
        "ترك {actor} تعليقًا",
    ),
    "commented_on_task": (
        "{actor} commented on a task",
        "{actor} がタスクにコメントしました",
        "{actor} comentó en una tarea",
        "{actor} a commenté une tâche",
        "{actor} 在任务下发表了评论",
        "{actor} ने एक टास्क पर टिप्पणी की",
        "علّق {actor} على مهمة",
    ),
    "replied": (
        "{actor} replied in a thread",
        "{actor} がスレッドで返信しました",
        "{actor} respondió en un hilo",
        "{actor} a répondu dans un fil de discussion",
        "{actor} 在帖子中回复了你",
        "{actor} ने थ्रेड में जवाब दिया",
        "ردّ {actor} في سلسلة رسائل",
    ),
    "assigned": (
        "{actor} assigned you a task",
        "{actor} があなたにタスクを割り当てました",
        "{actor} te asignó una tarea",
        "{actor} vous a assigné une tâche",
        "{actor} 给你分配了一个任务",
        "{actor} ने आपको एक टास्क सौंपा",
        "أسند {actor} إليك مهمة",
    ),
    "rule_moved": (
        "A rule moved your task",
        "ルールによりタスクが移動されました",
        "Una regla movió tu tarea",
        "Une règle a déplacé votre tâche",
        "一条规则移动了你的任务",
        "एक नियम ने आपका टास्क दूसरी जगह भेजा",
        "نقلت قاعدة مهمتك",
    ),
    "in_comment": (
        "In a comment",
        "コメント内",
        "En un comentario",
        "Dans un commentaire",
        "在评论中",
        "एक टिप्पणी में",
        "في تعليق",
    ),
    "in_task": (
        "In a task",
        "タスク内",
        "En una tarea",
        "Dans une tâche",
        "在任务中",
        "एक टास्क में",
        "في مهمة",
    ),
    "in_note": (
        "In a note",
        "ノート内",
        "En una nota",
        "Dans une note",
        "在笔记中",
        "एक नोट में",
        "في مذكرة",
    ),
    # A plain chat message in a chat of more than two.
    "in_chat": (
        "{actor} in {chat}",
        "{actor}（{chat}）",
        "{actor} en {chat}",
        "{actor} dans {chat}",
        "{actor}（{chat}）",
        "{chat} में {actor}",
        "{actor} في {chat}",
    ),
    "in_a_chat": (
        "{actor} in a chat",
        "{actor}（チャット）",
        "{actor} en un chat",
        "{actor} dans une discussion",
        "{actor}（群聊）",
        "एक चैट में {actor}",
        "{actor} في محادثة",
    ),
    # An Inbox item.
    "sent_message": (
        "{actor} sent you a message",
        "{actor} からメッセージが届きました",
        "{actor} te envió un mensaje",
        "{actor} vous a envoyé un message",
        "{actor} 给你发送了一条消息",
        "{actor} ने आपको मेसेज भेजा",
        "أرسل {actor} إليك رسالة",
    ),
    "join_team": (
        "{actor} asked to join your team",
        "{actor} がチームへの参加を希望しています",
        "{actor} pidió unirse a tu equipo",
        "{actor} demande à rejoindre votre équipe",
        "{actor} 申请加入你的团队",
        "{actor} ने आपकी टीम में शामिल होने का अनुरोध किया",
        "طلب {actor} الانضمام إلى فريقك",
    ),
    "join_project": (
        "{actor} asked to join your project",
        "{actor} がプロジェクトへの参加を希望しています",
        "{actor} pidió unirse a tu proyecto",
        "{actor} demande à rejoindre votre projet",
        "{actor} 申请加入你的项目",
        "{actor} ने आपके प्रोजेक्ट में शामिल होने का अनुरोध किया",
        "طلب {actor} الانضمام إلى مشروعك",
    ),
    "join_group": (
        "{actor} asked to join your group chat",
        "{actor} がグループチャットへの参加を希望しています",
        "{actor} pidió unirse a tu chat de grupo",
        "{actor} demande à rejoindre votre discussion de groupe",
        "{actor} 申请加入你的群聊",
        "{actor} ने आपकी ग्रुप चैट में शामिल होने का अनुरोध किया",
        "طلب {actor} الانضمام إلى محادثتك الجماعية",
    ),
    "note_access": (
        "{actor} requested access to your note",
        "{actor} があなたのノートへのアクセスを求めています",
        "{actor} pidió acceso a tu nota",
        "{actor} demande l’accès à votre note",
        "{actor} 请求访问你的笔记",
        "{actor} ने आपके नोट का एक्सेस माँगा है",
        "طلب {actor} الوصول إلى مذكرتك",
    ),
    "genos_report": (
        "Your Genos report",
        "Genos のレポート",
        "Tu informe de Genos",
        "Votre rapport Genos",
        "你的 Genos 报告",
        "आपकी Genos रिपोर्ट",
        "تقرير Genos الخاص بك",
    ),
    "new_item": (
        "New inbox item",
        "新しい受信箱項目",
        "Nuevo elemento en la bandeja",
        "Nouvel élément de boîte de réception",
        "新收件箱项目",
        "नया इनबॉक्स आइटम",
        "عنصر جديد في صندوق الوارد",
    ),
    # A reminder the person set.
    "reminder_message": (
        "Reminder about {name}'s message",
        "{name}さんのメッセージのリマインダー",
        "Recordatorio sobre el mensaje de {name}",
        "Rappel à propos du message de {name}",
        "{name} 的消息提醒",
        "{name} के मेसेज की याद",
        "تذكير برسالة {name}",
    ),
    "reminder_comment": (
        "Reminder about {name}'s comment",
        "{name}さんのコメントのリマインダー",
        "Recordatorio sobre el comentario de {name}",
        "Rappel à propos du commentaire de {name}",
        "{name} 的评论提醒",
        "{name} की टिप्पणी की याद",
        "تذكير بتعليق {name}",
    ),
    "reminder": (
        "Reminder",
        "リマインダー",
        "Recordatorio",
        "Rappel",
        "提醒",
        "रिमाइंडर",
        "تذكير",
    ),
    "reminder_todo": (
        "Reminder about your to-do",
        "To-Do のリマインダー",
        "Recordatorio sobre tu tarea pendiente",
        "Rappel à propos de votre tâche",
        "你的待办提醒",
        "आपके टू-डू की याद",
        "تذكير بمهمتك",
    ),
    "reminder_task": (
        "Reminder about your task",
        "タスクのリマインダー",
        "Recordatorio sobre tu tarea",
        "Rappel à propos de votre tâche de projet",
        "你的任务提醒",
        "आपके टास्क का रिमाइंडर",
        "تذكير بمهمة المشروع الخاصة بك",
    ),
    "reminder_milestone": (
        "Reminder for this milestone",
        "このマイルストーンのリマインダー",
        "Recordatorio de este hito",
        "Rappel pour ce jalon",
        "这个里程碑的提醒",
        "इस माइलस्टोन का रिमाइंडर",
        "تذكير بهذا المعلم",
    ),
    # An answer of the AI that the person left before it was done.
    "ai_answer_done": (
        "Your AI answer is ready",
        "AI による答えが完成しました",
        "Tu respuesta de IA está lista",
        "Votre réponse IA est prête",
        "你的 AI 答案已准备好",
        "आपका AI उत्तर तैयार है",
        "إجابتك AI جاهزة",
    ),
    "ai_answer_failed": (
        "Your AI answer didn't finish",
        "AI の回答が完了しませんでした",
        "Tu respuesta de IA no terminó",
        "Votre réponse IA n'est pas terminée",
        "你的 AI 回答未完成",
        "आपका AI उत्तर समाप्त नहीं हुआ",
        "إجابتك AI لم تنتهِ",
    ),
    # An answer to something the person asked for.
    "approved_join": (
        "Your request to join {name} was approved",
        "{name} への参加申請が承認されました",
        "Se aprobó tu solicitud para unirte a {name}",
        "Votre demande pour rejoindre {name} a été acceptée",
        "你加入 {name} 的申请已通过",
        "{name} में शामिल होने का आपका अनुरोध मंज़ूर हो गया",
        "تمت الموافقة على طلب انضمامك إلى {name}",
    ),
    "approved_note": (
        "Your request to access {name} was approved",
        "{name} へのアクセス申請が承認されました",
        "Se aprobó tu solicitud de acceso a {name}",
        "Votre demande d’accès à {name} a été acceptée",
        "你访问 {name} 的申请已通过",
        "{name} के एक्सेस का आपका अनुरोध मंज़ूर हो गया",
        "تمت الموافقة على طلب وصولك إلى {name}",
    ),
    # Between two teams.
    "connection_request": (
        "{team} would like to connect with your team",
        "{team} があなたのチームとの接続を希望しています",
        "{team} quiere conectarse con tu equipo",
        "{team} souhaite se connecter à votre équipe",
        "{team} 希望与你的团队建立连接",
        "{team} आपकी टीम से जुड़ना चाहती है",
        "يرغب {team} في الاتصال بفريقك",
    ),
    "connection_accepted": (
        "{team} accepted your connection request.",
        "{team} が接続リクエストを承認しました。",
        "{team} aceptó tu solicitud de conexión.",
        "{team} a accepté votre demande de connexion.",
        "{team} 接受了你的连接请求。",
        "{team} ने आपका कनेक्शन अनुरोध स्वीकार किया।",
        "قبل {team} طلب الاتصال.",
    ),
    "connection_declined": (
        "{team} declined your connection request.",
        "{team} が接続リクエストを辞退しました。",
        "{team} rechazó tu solicitud de conexión.",
        "{team} a refusé votre demande de connexion.",
        "{team} 拒绝了你的连接请求。",
        "{team} ने आपका कनेक्शन अनुरोध अस्वीकार किया।",
        "رفض {team} طلب الاتصال.",
    ),
    "share_accepted": (
        "{team} accepted the {thing} you shared",
        "{team} が、共有した{thing}を受け入れました",
        "{team} aceptó lo que compartiste: {thing}",
        "{team} a accepté ce que vous avez partagé : {thing}",
        "{team} 接受了你共享的{thing}",
        "{team} ने आपका साझा किया हुआ {thing} स्वीकार किया",
        "قبل {team} ما شاركته: {thing}",
    ),
    "share_declined": (
        "{team} declined the {thing} you shared",
        "{team} が、共有した{thing}を辞退しました",
        "{team} rechazó lo que compartiste: {thing}",
        "{team} a refusé ce que vous avez partagé : {thing}",
        "{team} 拒绝了你共享的{thing}",
        "{team} ने आपका साझा किया हुआ {thing} अस्वीकार किया",
        "رفض {team} ما شاركته: {thing}",
    ),
    "shared_with_you": (
        "{team} shared {thing} with your team",
        "{team} があなたのチームに{thing}を共有しました",
        "{team} compartió {thing} con tu equipo",
        "{team} a partagé {thing} avec votre équipe",
        "{team} 与你的团队共享了{thing}",
        "{team} ने आपकी टीम के साथ {thing} साझा किया",
        "شارك {team} {thing} مع فريقك",
    ),
    "thing_channel": (
        "chat",
        "チャット",
        "chat",
        "discussion",
        "聊天",
        "चैट",
        "محادثة",
    ),
    "thing_project": (
        "project",
        "プロジェクト",
        "proyecto",
        "projet",
        "项目",
        "प्रोजेक्ट",
        "مشروع",
    ),
    "thing_note_folder": (
        "note folder",
        "ノートフォルダ",
        "carpeta de notas",
        "dossier de notes",
        "笔记文件夹",
        "नोट फ़ोल्डर",
        "مجلد مذكرات",
    ),
    "thing_item": (
        "item",
        "アイテム",
        "elemento",
        "élément",
        "内容",
        "आइटम",
        "عنصر",
    ),
    "thing_something": (
        "something",
        "コンテンツ",
        "algo",
        "quelque chose",
        "内容",
        "कुछ",
        "شيئًا",
    ),
    # The ownership of a team.
    "ownership_asked": (
        "{actor} is requesting ownership of {team}",
        "{actor} が {team} のオーナー権限を申請しています",
        "{actor} solicita la propiedad de {team}",
        "{actor} demande la propriété de {team}",
        "{actor} 申请成为 {team} 的所有者",
        "{actor} ने {team} का स्वामित्व माँगा है",
        "يطلب {actor} ملكية {team}",
    ),
    "ownership_declined": (
        "Your ownership request for {team} was declined",
        "{team} のオーナー権限の申請は却下されました",
        "Se rechazó tu solicitud de propiedad de {team}",
        "Votre demande de propriété de {team} a été refusée",
        "你对 {team} 的所有权申请被拒绝",
        "{team} के स्वामित्व का आपका अनुरोध अस्वीकार हो गया",
        "تم رفض طلب ملكيتك لـ {team}",
    ),
    "ownership_given": (
        "You are now the owner of {team}",
        "{team} のオーナーになりました",
        "Ahora eres propietario de {team}",
        "Vous êtes désormais propriétaire de {team}",
        "你现在是 {team} 的所有者",
        "अब आप {team} के मालिक हैं",
        "أنت الآن مالك {team}",
    ),
    "ownership_taken": (
        "Ownership of {team} was transferred to a team editor",
        "{team} のオーナー権限はチームの編集者に移りました",
        "La propiedad de {team} pasó a un editor del equipo",
        "La propriété de {team} a été transférée à un éditeur de l’équipe",
        "{team} 的所有权已转给一位团队编辑者",
        "{team} का स्वामित्व टीम के एक एडिटर को सौंप दिया गया",
        "نُقلت ملكية {team} إلى أحد محرري الفريق",
    ),
    # Reports of what people wrote.
    "report_request": (
        "Somebody reported {item}",
        "{item}が通報されました",
        "Alguien denunció {item}",
        "Quelqu’un a signalé {item}",
        "有人举报了{item}",
        "किसी ने {item} की रिपोर्ट की",
        "أبلغ شخص ما عن {item}",
    ),
    "report_answered": (
        "Your report of {item} was answered",
        "{item}の通報に回答がありました",
        "Respondieron a tu denuncia de {item}",
        "Votre signalement a reçu une réponse : {item}",
        "你对{item}的举报已得到回复",
        "{item} की आपकी रिपोर्ट का जवाब आ गया",
        "تم الرد على بلاغك عن {item}",
    ),
    "reported_message": (
        "a message",
        "メッセージ",
        "un mensaje",
        "un message",
        "一条消息",
        "एक मेसेज",
        "رسالة",
    ),
    "reported_comment": (
        "a comment",
        "コメント",
        "un comentario",
        "un commentaire",
        "一条评论",
        "एक टिप्पणी",
        "تعليق",
    ),
    "reported_note": (
        "a note",
        "ノート",
        "una nota",
        "une note",
        "一篇笔记",
        "एक नोट",
        "مذكرة",
    ),
    "reported_person": (
        "a person",
        "ユーザー",
        "una persona",
        "une personne",
        "一位用户",
        "एक व्यक्ति",
        "شخص",
    ),
    "reported_answer": (
        "an answer from Genos",
        "Genos の回答",
        "una respuesta de Genos",
        "une réponse de Genos",
        "Genos 的一条回答",
        "Genos का एक जवाब",
        "إجابة من Genos",
    ),
    "deleted_message": (
        "Your message was deleted",
        "あなたのメッセージは削除されました",
        "Se eliminó tu mensaje",
        "Votre message a été supprimé",
        "你的消息已被删除",
        "आपका मेसेज हटा दिया गया",
        "تم حذف رسالتك",
    ),
    "deleted_comment": (
        "Your comment was deleted",
        "あなたのコメントは削除されました",
        "Se eliminó tu comentario",
        "Votre commentaire a été supprimé",
        "你的评论已被删除",
        "आपकी टिप्पणी हटा दी गई",
        "تم حذف تعليقك",
    ),
    "deleted_note": (
        "Your note was deleted",
        "あなたのノートは削除されました",
        "Se eliminó tu nota",
        "Votre note a été supprimée",
        "你的笔记已被删除",
        "आपका नोट हटा दिया गया",
        "تم حذف مذكرتك",
    ),
    # A skill the person wrote or ran.
    "skill_held": (
        "Your skill /{slug} is waiting for a review",
        "スキル /{slug} は確認待ちです",
        "Tu skill /{slug} está pendiente de revisión",
        "Votre skill /{slug} attend une vérification",
        "你的技能 /{slug} 正在等待审核",
        "आपका स्किल /{slug} समीक्षा का इंतज़ार कर रहा है",
        "مهارتك /{slug} بانتظار المراجعة",
    ),
    "skill_hidden": (
        "Your skill /{slug} was hidden after reports",
        "スキル /{slug} は報告により非表示になりました",
        "Tu skill /{slug} se ocultó tras varias denuncias",
        "Votre skill /{slug} a été masqué après des signalements",
        "你的技能 /{slug} 因举报已被隐藏",
        "रिपोर्ट के बाद आपका स्किल /{slug} छिपा दिया गया",
        "أُخفيت مهارتك /{slug} بعد بلاغات",
    ),
    "skill_taken_down": (
        "Your skill /{slug} was taken down",
        "スキル /{slug} は公開停止になりました",
        "Se retiró tu skill /{slug}",
        "Votre skill /{slug} a été retiré",
        "你的技能 /{slug} 已被下架",
        "आपका स्किल /{slug} हटा लिया गया",
        "أُزيلت مهارتك /{slug}",
    ),
    "skill_listed": (
        "Your skill /{slug} is now listed in Genos Hub",
        "スキル /{slug} が Genos Hub に掲載されました",
        "Tu skill /{slug} ya aparece en Genos Hub",
        "Votre skill /{slug} figure désormais dans Genos Hub",
        "你的技能 /{slug} 已在 Genos Hub 上架",
        "आपका स्किल /{slug} अब Genos Hub में है",
        "أصبحت مهارتك /{slug} مدرجة في Genos Hub",
    ),
    "skill_restored": (
        "Your skill /{slug} is back",
        "スキル /{slug} が復元されました",
        "Tu skill /{slug} está de vuelta",
        "Votre skill /{slug} est de retour",
        "你的技能 /{slug} 已恢复",
        "आपका स्किल /{slug} वापस आ गया",
        "عادت مهارتك /{slug}",
    ),
    "skill_harmful": (
        "The skill /{slug} was removed as harmful",
        "スキル /{slug} は有害と判断され、停止されました",
        "El skill /{slug} se retiró por ser dañino",
        "Le skill /{slug} a été retiré car nuisible",
        "技能 /{slug} 因有害已被移除",
        "स्किल /{slug} को हानिकारक मानकर हटा दिया गया",
        "أُزيلت المهارة /{slug} لأنها ضارة",
    ),
    # A pull request that needs the person.
    "pr_review_requested": (
        "Review requested",
        "レビューを依頼されました",
        "Te pidieron una revisión",
        "Une revue vous est demandée",
        "请你审查",
        "आपसे रिव्यू माँगा गया है",
        "طُلبت منك المراجعة",
    ),
    "pr_changes_requested": (
        "Changes requested",
        "変更を依頼されました",
        "Se pidieron cambios",
        "Des modifications sont demandées",
        "需要修改",
        "बदलाव माँगे गए हैं",
        "طُلبت تغييرات",
    ),
    "pr_approved": (
        "PR approved",
        "PR が承認されました",
        "PR aprobado",
        "PR approuvée",
        "PR 已通过审查",
        "PR मंज़ूर हो गया",
        "تمت الموافقة على PR",
    ),
    "pr_ci_failing": (
        "CI failing",
        "CI が失敗しています",
        "CI está fallando",
        "La CI échoue",
        "CI 未通过",
        "CI विफल हो रहा है",
        "فحوصات CI تفشل",
    ),
    "pr_ready": (
        "Ready to merge",
        "マージできます",
        "Listo para fusionar",
        "Prêt à fusionner",
        "可以合并了",
        "मर्ज के लिए तैयार",
        "جاهز للدمج",
    ),
    # What the person's AI app did.
    "ai_app.withApp": (
        "{app} {sentence}",
        "{app} が{sentence}",
        "{app} {sentence}",
        "{app} {sentence}",
        "{app} {sentence}",
        "{app} {sentence}",
        "{app} {sentence}",
    ),
    "ai_app.createdTask": (
        "created task {name}",
        "タスク {name} を作成しました",
        "creó la tarea {name}",
        "a créé la tâche {name}",
        "创建了任务 {name}",
        "ने टास्क {name} बनाया",
        "أنشأ المهمة {name}",
    ),
    "ai_app.createdTasks": (
        "created {count} tasks",
        "{count} 件のタスクを作成しました",
        "creó {count} tareas",
        "a créé {count} tâches",
        "创建了 {count} 个任务",
        "ने {count} टास्क बनाए",
        "أنشأ {count} مهام",
    ),
    "ai_app.createdMilestone": (
        "created milestone {name}",
        "マイルストーン {name} を作成しました",
        "creó el hito {name}",
        "a créé le jalon {name}",
        "创建了里程碑 {name}",
        "ने माइलस्टोन {name} बनाया",
        "أنشأ المعلم {name}",
    ),
    "ai_app.createdMilestoneWithTasks": (
        "created milestone {name} with {taskCount} tasks",
        "マイルストーン {name} とタスク {taskCount} 件を作成しました",
        "creó el hito {name} con {taskCount} tareas",
        "a créé le jalon {name} avec {taskCount} tâches",
        "创建了里程碑 {name} 及 {taskCount} 个任务",
        "ने माइलस्टोन {name} और {taskCount} टास्क बनाए",
        "أنشأ المعلم {name} مع {taskCount} مهام",
    ),
    "ai_app.createdNote": (
        "created note {name}",
        "ノート {name} を作成しました",
        "creó la nota {name}",
        "a créé la note {name}",
        "创建了笔记 {name}",
        "ने नोट {name} बनाया",
        "أنشأ الملاحظة {name}",
    ),
    "ai_app.editedNote": (
        "edited note {name}",
        "ノート {name} を編集しました",
        "editó la nota {name}",
        "a modifié la note {name}",
        "编辑了笔记 {name}",
        "ने नोट {name} संपादित किया",
        "عدّل الملاحظة {name}",
    ),
    "ai_app.commentedNote": (
        "commented on note {name}",
        "ノート {name} にコメントしました",
        "comentó la nota {name}",
        "a commenté la note {name}",
        "评论了笔记 {name}",
        "ने नोट {name} पर टिप्पणी की",
        "علّق على الملاحظة {name}",
    ),
    "ai_app.createdTodo": (
        "added to-do {name}",
        "To-Do {name} を追加しました",
        "añadió la tarea pendiente {name}",
        "a ajouté la tâche à faire {name}",
        "添加了待办 {name}",
        "ने टू-डू {name} जोड़ा",
        "أضاف المهمة {name}",
    ),
    "ai_app.statusTask": (
        "set {name} to {status}",
        "{name} を {status} にしました",
        "puso {name} en {status}",
        "a mis {name} sur {status}",
        "将 {name} 设为 {status}",
        "ने {name} को {status} किया",
        "جعل {name} {status}",
    ),
    "ai_app.statusTasks": (
        "set {count} tasks to {status}",
        "{count} 件のタスクを {status} にしました",
        "puso {count} tareas en {status}",
        "a mis {count} tâches sur {status}",
        "将 {count} 个任务设为 {status}",
        "ने {count} टास्क को {status} किया",
        "جعل {count} مهام {status}",
    ),
    "ai_app.statusTasksMixed": (
        "changed the status of {count} tasks",
        "{count} 件のタスクのステータスを変更しました",
        "cambió el estado de {count} tareas",
        "a changé le statut de {count} tâches",
        "更改了 {count} 个任务的状态",
        "ने {count} टास्क की स्थिति बदली",
        "غيّر حالة {count} مهام",
    ),
    "ai_app.statusMilestone": (
        "set milestone {name} to {status}",
        "マイルストーン {name} を {status} にしました",
        "puso el hito {name} en {status}",
        "a mis le jalon {name} sur {status}",
        "将里程碑 {name} 设为 {status}",
        "ने माइलस्टोन {name} को {status} किया",
        "جعل المعلم {name} {status}",
    ),
    "ai_app.commented": (
        "commented on {name}",
        "{name} にコメントしました",
        "comentó en {name}",
        "a commenté {name}",
        "评论了 {name}",
        "ने {name} पर टिप्पणी की",
        "علّق على {name}",
    ),
    "ai_app.deletedComment": (
        "deleted a comment on {name}",
        "{name} のコメントを削除しました",
        "eliminó un comentario en {name}",
        "a supprimé un commentaire sur {name}",
        "删除了 {name} 上的一条评论",
        "ने {name} पर एक टिप्पणी हटाई",
        "حذف تعليقًا على {name}",
    ),
    "ai_app.deletedTask": (
        "deleted task {name}",
        "タスク {name} を削除しました",
        "eliminó la tarea {name}",
        "a supprimé la tâche {name}",
        "删除了任务 {name}",
        "ने टास्क {name} हटाया",
        "حذف المهمة {name}",
    ),
    "ai_app.deletedNote": (
        "deleted note {name}",
        "ノート {name} を削除しました",
        "eliminó la nota {name}",
        "a supprimé la note {name}",
        "删除了笔记 {name}",
        "ने नोट {name} हटाया",
        "حذف الملاحظة {name}",
    ),
    "ai_app.deletedMilestone": (
        "deleted milestone {name}",
        "マイルストーン {name} を削除しました",
        "eliminó el hito {name}",
        "a supprimé le jalon {name}",
        "删除了里程碑 {name}",
        "ने माइलस्टोन {name} हटाया",
        "حذف المعلم {name}",
    ),
    "ai_app.deletedTodo": (
        "deleted to-do {name}",
        "To-Do {name} を削除しました",
        "eliminó la tarea pendiente {name}",
        "a supprimé la tâche à faire {name}",
        "删除了待办 {name}",
        "ने टू-डू {name} हटाया",
        "حذف المهمة {name}",
    ),
    "ai_app.sharedNote": (
        "shared a note with someone",
        "ノートを誰かと共有しました",
        "compartió una nota con alguien",
        "a partagé une note avec quelqu'un",
        "与某人共享了一条笔记",
        "ने किसी के साथ एक नोट साझा किया",
        "شارك ملاحظة مع شخص ما",
    ),
    "ai_app.unsharedNote": (
        "stopped sharing a note with someone",
        "ノートの共有を解除しました",
        "dejó de compartir una nota con alguien",
        "a cessé de partager une note avec quelqu'un",
        "停止与某人共享一条笔记",
        "ने किसी के साथ एक नोट साझा करना बंद किया",
        "أوقف مشاركة ملاحظة مع شخص ما",
    ),
    "ai_app.projectMemberAdded": (
        "added someone to project {name}",
        "プロジェクト {name} にメンバーを追加しました",
        "añadió a alguien al proyecto {name}",
        "a ajouté quelqu'un au projet {name}",
        "将某人添加到项目 {name}",
        "ने प्रोजेक्ट {name} में किसी को जोड़ा",
        "أضاف شخصًا إلى المشروع {name}",
    ),
    "ai_app.projectMemberRole": (
        "changed a member's role in project {name}",
        "プロジェクト {name} のメンバーの役割を変更しました",
        "cambió el rol de un miembro del proyecto {name}",
        "a changé le rôle d'un membre du projet {name}",
        "更改了项目 {name} 中一名成员的角色",
        "ने प्रोजेक्ट {name} में एक सदस्य की भूमिका बदली",
        "غيّر دور عضو في المشروع {name}",
    ),
    "ai_app.projectMemberRemoved": (
        "removed someone from project {name}",
        "プロジェクト {name} からメンバーを削除しました",
        "quitó a alguien del proyecto {name}",
        "a retiré quelqu'un du projet {name}",
        "将某人从项目 {name} 中移除",
        "ने प्रोजेक्ट {name} से किसी को हटाया",
        "أزال شخصًا من المشروع {name}",
    ),
    "ai_app.refusalBurst": (
        "was refused many requests in a minute",
        "1 分間に多数のリクエストを拒否されました",
        "recibió muchas solicitudes rechazadas en un minuto",
        "a vu de nombreuses requêtes refusées en une minute",
        "在一分钟内被拒绝了大量请求",
        "के कई अनुरोध एक मिनट में अस्वीकार हुए",
        "رُفضت له طلبات كثيرة في دقيقة واحدة",
    ),
    "ai_app.appConnected": (
        "was connected to your account",
        "あなたのアカウントに接続されました",
        "se conectó a tu cuenta",
        "a été connecté à votre compte",
        "已连接到你的账户",
        "आपके खाते से जोड़ा गया",
        "تم ربطه بحسابك",
    ),
    "ai_app.apiKeyCreated": (
        "API key was created",
        "API キーとして作成されました",
        "se creó como clave de API",
        "a été créée comme clé d’API",
        "API 密钥已创建",
        "API कुंजी बनाई गई",
        "تم إنشاء مفتاح API",
    ),
    "ai_app.keyLeaked": (
        "GitHub found one of your API keys in a public place, so Genos revoked it. Create a new key if you still need one.",
        "公開されている場所で、あなたの API キーの 1 つを GitHub が検出したため、Genos が取り消しました。まだ必要な場合は、新しいキーを作成してください。",
        "GitHub encontró una de tus claves de API en un lugar público, así que Genos la revocó. Crea una clave nueva si todavía la necesitas.",
        "GitHub a trouvé l'une de vos clés d'API dans un endroit public, Genos l'a donc révoquée. Créez une nouvelle clé si vous en avez encore besoin.",
        "GitHub 在公开位置发现了你的一个 API 密钥，因此 Genos 已将其撤销。如果仍需要，请创建一个新密钥。",
        "GitHub को आपकी एक API कुंजी किसी सार्वजनिक जगह पर मिली, इसलिए Genos ने उसे रद्द कर दिया। अगर अब भी ज़रूरत है, तो नई कुंजी बनाएँ।",
        "عثر GitHub على أحد مفاتيح API الخاصة بك في مكان عام، لذا ألغاه Genos. أنشئ مفتاحًا جديدًا إذا كنت لا تزال بحاجة إليه.",
    ),
    "ai_app.fallback": (
        "made a change",
        "変更を加えました",
        "hizo un cambio",
        "a fait une modification",
        "做了一项更改",
        "ने एक बदलाव किया",
        "أجرى تغييرًا",
    ),
}


def code(language: str | None) -> str:
    """The language the words are said in for `language` ("ja-JP" is Japanese)."""
    primary = (language or "").strip().lower().split("-")[0]
    return primary if primary in LANGUAGES else "en"


class Words(str):
    """A title (or a line of ours) that can be said again in the language of each reader."""

    _say: Callable[[str | None], str]
    #: What `say` was called with, for a title that is stored and read again (`stored`).
    spec: dict[str, Any] | None

    def __new__(
        cls,
        say_in: Callable[[str | None], str],
        spec: dict[str, Any] | None = None,
        reads: str | None = "en",
    ):
        words = super().__new__(cls, say_in(reads))
        words._say, words.spec = say_in, spec
        return words

    def in_language(self, language: str | None) -> str:
        return self._say(language)

    # It never changes; the default would build it again from the English text alone.
    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self


def in_language(words, language: str | None):
    """`words` for a reader of `language`; what a person wrote stays as it is."""
    again = getattr(words, "in_language", None)
    return words if again is None else again(language)


def for_reader(words: Words, language: str | None) -> Words:
    """`words` that read in `language` also to a caller that does not say them again."""
    return Words(words.in_language, words.spec, language)


def translatable(words) -> bool:
    return hasattr(words, "in_language")


def _fill(key: str, language: str | None, fields: dict[str, Any]) -> str:
    template = _WORDS[key][LANGUAGES.index(code(language))]
    values = {name: in_language(value, language) for name, value in fields.items()}
    return template.format(**values).strip()


def say(key: str, **fields: Any) -> Words:
    spec = {"key": key, "fields": {name: str(value) for name, value in fields.items()}}
    return Words(lambda language: _fill(key, language, fields), spec)


def stored(spec, title: str) -> str:
    """`title` of an item Genos wrote, as `Words` when `spec` (`Words.spec`, kept beside it) still
    says the same: a title somebody changed since, or an unknown key, stays as it reads."""
    try:
        words = say(spec["key"], **spec.get("fields", {}))
    except (KeyError, TypeError, IndexError, AttributeError, ValueError):
        return title
    return words if words == title else title


def actor(name: str) -> str:
    """A person's name, or our words when `name` is one of the two that stand for none."""
    for key in ("someone", "your_ai_app"):
        if name == _WORDS[key][0]:
            return say(key)
    return name


def fixed(title: str) -> str:
    """A title written elsewhere in English (the two of an AI answer, whose writer is in the
    search engine), as `Words`."""
    for key in ("ai_answer_done", "ai_answer_failed"):
        if title == _WORDS[key][0]:
            return say(key)
    return title


def ai_app(app: str, meta: dict[str, Any]) -> Words:
    """ "<app> <sentence>" for what the person's AI app did. In English the server's own sentence
    (`mcp_notice.push_title`); else the sentence the web app shows for the same facts
    (genos-frontend `aiAppNotice.ts`)."""

    def _say(language: str | None) -> str:
        from origin.services.mcp_notice import push_title  # noqa: PLC0415 - it reaches back here

        if code(language) == "en":
            return push_title(meta, in_language(app, language))
        if meta.get("verb") == "revoked" and meta.get("action") == "leaked_key":
            return _fill("ai_app.keyLeaked", language, {})
        key, fields = _ai_app_sentence(meta)
        sentence = _fill(f"ai_app.{key}", language, fields)
        return _fill(
            "ai_app.withApp", language, {"app": in_language(app, language), "sentence": sentence}
        )

    return Words(_say)


# (verb, kind) -> the web app's sentence, for those that need no further look.
_AI_APP_SENTENCES = {
    ("created", "note"): "createdNote",
    ("created", "todo"): "createdTodo",
    ("edited", "note"): "editedNote",
    ("commented", "note"): "commentedNote",
    ("deleted", "task"): "deletedTask",
    ("deleted", "note"): "deletedNote",
    ("deleted", "milestone"): "deletedMilestone",
    ("deleted", "todo"): "deletedTodo",
    ("refused", "burst"): "refusalBurst",
}
_MEMBER_SENTENCES = {"remove": "projectMemberRemoved", "set_role": "projectMemberRole"}


def _ai_app_sentence(meta: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    verb, kind, action = meta.get("verb"), meta.get("kind"), meta.get("action")
    items = meta.get("items") or []
    first = items[0] if items else {}
    # The id where there is one, as the English title has it: the line under the title names
    # the thing already.
    name = str(first.get("displayId") or first.get("title") or "")
    count = int(meta.get("count") or 1)
    status = str(meta.get("status") or "")
    fields = {"name": name, "count": count, "status": status}
    if verb == "created" and kind == "task":
        return ("createdTasks" if count > 1 else "createdTask"), fields
    if verb == "created" and kind == "milestone":
        tasks = meta.get("taskCount")
        if tasks:
            return "createdMilestoneWithTasks", {**fields, "taskCount": tasks}
        return "createdMilestone", fields
    if verb == "status" and kind == "milestone":
        return "statusMilestone", fields
    if verb == "status" and kind == "task":
        if count > 1:
            return ("statusTasks" if status else "statusTasksMixed"), fields
        if status:
            return "statusTask", fields
    if verb == "commented" and kind != "note":
        return "commented", fields
    if verb == "deleted" and kind == "comment":
        return "deletedComment", fields
    if verb == "sharing" and kind == "note":
        return ("unsharedNote" if action == "unshare" else "sharedNote"), fields
    if verb == "members" and kind == "project":
        return _MEMBER_SENTENCES.get(action, "projectMemberAdded"), fields
    if verb == "connected" and kind == "app":
        return ("apiKeyCreated" if action == "api_key" else "appConnected"), fields
    return _AI_APP_SENTENCES.get((verb, kind), "fallback"), fields
