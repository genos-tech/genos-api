"""What a failed schedule's row and a refused save say (MIP-3936), in the schedule owner's language.

The run raises its reason in English (`ScheduleRunError`); `line` says it in the owner's language
when it is stored or shown. A sentence that is not here (a skill's own words) stays as it is. Each row is (English, then the languages of `report_words.LOCALES`), and
every translation fits the 200 characters a row's error keeps.
"""

# fmt: off
# ruff: noqa: E501

from __future__ import annotations

import re

from origin.services import schedule_strings
from origin.services.report_words import LOCALES

# What an unexpected failure says: the error's type goes to the log, never to a person.
RUN_ERROR_SENTENCE = "Something went wrong during this run. Try again later."
# A stored line that is only an error's type ("ValueError", "ClientError 429 RESOURCE_EXHAUSTED").
_TYPE_NAME = re.compile(r"[A-Za-z_]\w*(?: \d{3})?(?: [A-Z][A-Z_]*)?")
# Refusals that say the same as a row below, for the form's own fields.
_SAME_AS = {
    "A milestone dashboard needs `milestone_id`.": "This dashboard needs a milestone: choose one in the schedule.",
    "A project dashboard needs `project_id`.": "This dashboard needs a project: choose one in the schedule.",
}

_ROWS: tuple[tuple[str, ...], ...] = (
    ("Something went wrong during this run. Try again later.", "実行中に問題が発生しました。時間をおいてもう一度お試しください。", "Algo salió mal en esta ejecución. Inténtalo más tarde.", "Un problème est survenu pendant cette exécution. Réessayez plus tard.", "本次运行出错了。请稍后再试。", "حدث خطأ أثناء هذا التشغيل. حاول لاحقًا.", "इस रन के दौरान कुछ गड़बड़ हुई। बाद में फिर कोशिश करें।"),
    ("A schedule needs a name.", "スケジュールに名前を付けてください。", "La programación necesita un nombre.", "La planification doit avoir un nom.", "请为日程填写名称。", "الجدولة تحتاج إلى اسم.", "शेड्यूल का नाम ज़रूरी है।"),
    ("That time has already passed, so the schedule would never run. Pick a later date.", "その日時は過ぎているため実行されません。後の日付を選んでください。", "Esa hora ya pasó, así que nunca se ejecutaría. Elige una fecha posterior.", "Cette heure est déjà passée : rien ne serait exécuté. Choisissez une date ultérieure.", "该时间已过，日程永远不会运行。请选择更晚的日期。", "هذا الوقت قد مضى، فلن تعمل الجدولة أبدًا. اختر تاريخًا لاحقًا.", "वह समय बीत चुका है, इसलिए शेड्यूल कभी नहीं चलेगा। बाद की तारीख चुनें।"),
    ("Run now is unavailable for a moment. Try again shortly.", "「今すぐ実行」は一時的に使えません。少ししてからもう一度お試しください。", "«Ejecutar ahora» no está disponible por un momento. Inténtalo en breve.", "« Exécuter maintenant » est momentanément indisponible. Réessayez bientôt.", "“立即运行”暂时不可用。请稍后再试。", "التشغيل الفوري غير متاح للحظات. حاول بعد قليل.", "“अभी चलाएँ” कुछ पल के लिए उपलब्ध नहीं है। थोड़ी देर में कोशिश करें।"),
    ("This schedule is running right now. Try again in a minute.", "このスケジュールは実行中です。1分後にもう一度お試しください。", "Esta programación se está ejecutando. Inténtalo en un minuto.", "Cette planification est en cours d'exécution. Réessayez dans une minute.", "该日程正在运行。请一分钟后再试。", "هذه الجدولة قيد التشغيل الآن. حاول بعد دقيقة.", "यह शेड्यूल अभी चल रहा है। एक मिनट में कोशिश करें।"),
    ("Genos is busy making other reports. Try again in a minute.", "Genosは他のレポートを作成中です。1分後にもう一度お試しください。", "Genos está preparando otros informes. Inténtalo en un minuto.", "Genos prépare d'autres rapports. Réessayez dans une minute.", "Genos 正在生成其他报告。请一分钟后再试。", "‏Genos مشغول بإعداد تقارير أخرى. حاول بعد دقيقة.", "Genos दूसरी रिपोर्टें बना रहा है। एक मिनट में कोशिश करें।"),
    ("The report could not be started. Try again in a minute.", "レポートを開始できませんでした。1分後にもう一度お試しください。", "No se pudo iniciar el informe. Inténtalo en un minuto.", "Impossible de lancer le rapport. Réessayez dans une minute.", "无法启动报告。请一分钟后再试。", "تعذر بدء التقرير. حاول بعد دقيقة.", "रिपोर्ट शुरू नहीं हो सकी। एक मिनट में कोशिश करें।"),
    ("The report could not be made. Try again.", "レポートを作成できませんでした。もう一度お試しください。", "No se pudo crear el informe. Inténtalo de nuevo.", "Impossible de créer le rapport. Réessayez.", "无法生成报告。请重试。", "تعذر إعداد التقرير. حاول مرة أخرى.", "रिपोर्ट नहीं बन सकी। फिर कोशिश करें।"),
    ("Schedule not found.", "スケジュールが見つかりません。", "No se encontró la programación.", "Planification introuvable.", "未找到该日程。", "لم يُعثر على الجدولة.", "शेड्यूल नहीं मिला।"),
    ("You are not a member of this team, so you cannot schedule jobs in it.", "このチームのメンバーではないため、スケジュールを設定できません。", "No eres miembro de este equipo, así que no puedes programar tareas en él.", "Vous n'êtes pas membre de cette équipe : vous ne pouvez rien y planifier.", "你不是该团队的成员，无法在其中安排任务。", "لست عضوًا في هذا الفريق، فلا يمكنك الجدولة فيه.", "आप इस टीम के सदस्य नहीं हैं, इसलिए इसमें शेड्यूल नहीं बना सकते।"),
    ("Skills are not available right now.", "現在スキルは利用できません。", "Las skills no están disponibles ahora.", "Les compétences ne sont pas disponibles pour le moment.", "目前无法使用技能。", "المهارات غير متاحة الآن.", "स्किल अभी उपलब्ध नहीं हैं।"),
    ("That skill was not found, or you may not run it.", "そのスキルが見つからないか、実行する権限がありません。", "No se encontró esa skill o no puedes ejecutarla.", "Compétence introuvable, ou vous ne pouvez pas l'exécuter.", "未找到该技能，或你无权运行它。", "لم يُعثر على هذه المهارة، أو لا يحق لك تشغيلها.", "वह स्किल नहीं मिली, या आप उसे नहीं चला सकते।"),
    ("Run this skill once in Genos and confirm it before you schedule it: nobody is there to confirm it when the schedule runs.", "予約する前に、このスキルをGenosで一度実行して確認してください。予約実行時には確認する人がいません。", "Antes de programarla, ejecuta esta skill una vez en Genos y confírmala: al ejecutarse no habrá nadie para confirmarla.", "Exécutez d'abord cette compétence dans Genos et confirmez-la : personne ne pourra le faire à l'heure prévue.", "安排之前，请先在 Genos 中运行一次该技能并确认：定时运行时无人能确认。", "شغّل هذه المهارة مرة في Genos وأكّدها قبل جدولتها: لن يكون هناك من يؤكدها وقت التشغيل.", "शेड्यूल करने से पहले इस स्किल को Genos में एक बार चलाकर पुष्टि करें: तय समय पर पुष्टि करने वाला कोई नहीं होगा।"),
    ("This skill has no published version yet. Share it with your team to publish one, then schedule it.", "このスキルには公開版がありません。チームに共有して公開してから予約してください。", "Esta skill aún no tiene versión publicada. Compártela con tu equipo para publicarla y luego prográmala.", "Cette compétence n'a pas de version publiée. Partagez-la avec l'équipe, puis planifiez-la.", "该技能尚无已发布版本。请先与团队共享以发布，然后再安排。", "لا توجد نسخة منشورة من هذه المهارة. شاركها مع فريقك لنشرها ثم جدولها.", "इस स्किल का कोई प्रकाशित संस्करण नहीं है। इसे टीम से साझा करके प्रकाशित करें, फिर शेड्यूल करें।"),
    ("This dashboard's note is already saved in another place. Delete the schedule to save a new page somewhere else, or move the note itself.", "このダッシュボードのノートは別の場所に保存済みです。別の場所にするにはスケジュールを削除するか、ノートを移動してください。", "La nota de este panel ya está en otro lugar. Elimina la programación para guardar una página nueva en otro sitio, o mueve la nota.", "La note de ce tableau de bord est déjà ailleurs. Supprimez la planification pour en créer une autre, ou déplacez la note.", "该看板的笔记已保存在其他位置。请删除日程以便在别处保存新页面，或直接移动笔记。", "ملاحظة هذه اللوحة محفوظة في مكان آخر. احذف الجدولة لحفظ صفحة جديدة في غيره، أو انقل الملاحظة.", "इस डैशबोर्ड की नोट कहीं और सहेजी है। नया पेज दूसरी जगह सहेजने के लिए शेड्यूल हटाएँ, या नोट को ही ले जाएँ।"),
    ("That job no longer exists.", "このジョブはもう存在しません。", "Ese trabajo ya no existe.", "Cette tâche planifiée n'existe plus.", "该作业已不存在。", "لم تعد هذه المهمة المجدولة موجودة.", "वह जॉब अब मौजूद नहीं है।"),
    ("The job returned a report in the wrong shape.", "ジョブが返したレポートの形式が正しくありません。", "El trabajo devolvió un informe con un formato incorrecto.", "La tâche a renvoyé un rapport au mauvais format.", "作业返回的报告格式不正确。", "أعادت المهمة تقريرًا بتنسيق غير صحيح.", "जॉब ने गलत प्रारूप की रिपोर्ट लौटाई।"),
    ("The run stopped before it finished (the server may have restarted). It was not retried: run it again.", "実行は完了前に停止しました(サーバーが再起動した可能性があります)。再試行していないため、もう一度実行してください。", "La ejecución se detuvo antes de terminar (quizá se reinició el servidor). No se reintentó: ejecútala de nuevo.", "L'exécution s'est arrêtée avant la fin (le serveur a peut-être redémarré). Pas de nouvel essai : relancez-la.", "运行在完成前停止（服务器可能已重启）。未自动重试：请重新运行。", "توقف التشغيل قبل أن ينتهي (ربما أعيد تشغيل الخادم). لم تُعَد المحاولة: شغّله مجددًا.", "रन पूरा होने से पहले रुक गया (शायद सर्वर दोबारा चालू हुआ)। दोबारा कोशिश नहीं हुई: इसे फिर चलाएँ।"),
    ("The report took too long and was stopped. It was not retried.", "レポートに時間がかかりすぎたため停止しました。再試行はしていません。", "El informe tardó demasiado y se detuvo. No se reintentó.", "Le rapport a pris trop de temps et a été arrêté. Aucun nouvel essai.", "报告耗时过长，已停止。未重试。", "استغرق التقرير وقتًا طويلًا فأوقف. لم تُعَد المحاولة.", "रिपोर्ट में बहुत समय लगा और उसे रोक दिया गया। दोबारा कोशिश नहीं हुई।"),
    ("The chat this report is posted in is no longer available to you.", "このレポートの投稿先チャットは利用できなくなりました。", "El chat donde se publica este informe ya no está disponible para ti.", "La discussion où ce rapport est publié ne vous est plus accessible.", "你已无法访问发布此报告的聊天。", "لم تعد المحادثة التي يُنشر فيها هذا التقرير متاحة لك.", "जिस चैट में यह रिपोर्ट पोस्ट होती है वह अब आपके लिए उपलब्ध नहीं है।"),
    ("That chat is no longer available to you, so the message was not sent.", "そのチャットは利用できなくなったため、メッセージは送信されませんでした。", "Ese chat ya no está disponible para ti, así que el mensaje no se envió.", "Cette discussion ne vous est plus accessible : le message n'a pas été envoyé.", "你已无法访问该聊天，因此消息未发送。", "لم تعد المحادثة متاحة لك، لذا لم تُرسل الرسالة.", "वह चैट अब आपके लिए उपलब्ध नहीं है, इसलिए संदेश नहीं भेजा गया।"),
    ("That chat was not found.", "そのチャットは見つかりません。", "No se encontró ese chat.", "Cette discussion est introuvable.", "未找到该聊天。", "لم يُعثر على هذه المحادثة.", "वह चैट नहीं मिली।"),
    ("Pick the group chat or project chat to send the message to.", "メッセージを送るグループチャットかプロジェクトチャットを選んでください。", "Elige el chat de grupo o de proyecto al que enviar el mensaje.", "Choisissez la discussion de groupe ou de projet où envoyer le message.", "请选择要发送消息的群聊或项目聊天。", "اختر محادثة جماعية أو محادثة مشروع لإرسال الرسالة إليها.", "संदेश भेजने के लिए ग्रुप चैट या प्रोजेक्ट चैट चुनें।"),
    ("A scheduled message can be sent to a group chat or a project chat.", "予約メッセージはグループチャットかプロジェクトチャットに送れます。", "Un mensaje programado puede enviarse a un chat de grupo o de proyecto.", "Un message programmé peut être envoyé dans une discussion de groupe ou de projet.", "定时消息只能发送到群聊或项目聊天。", "يمكن إرسال رسالة مجدولة إلى محادثة جماعية أو محادثة مشروع.", "निर्धारित संदेश ग्रुप चैट या प्रोजेक्ट चैट में भेजा जा सकता है।"),
    ("That chat is archived, so no message can be sent to it.", "そのチャットはアーカイブされているため、メッセージを送れません。", "Ese chat está archivado, así que no se le pueden enviar mensajes.", "Cette discussion est archivée : aucun message ne peut y être envoyé.", "该聊天已归档，无法向其发送消息。", "هذه المحادثة مؤرشفة، لذا لا يمكن إرسال رسائل إليها.", "वह चैट आर्काइव है, इसलिए उसमें संदेश नहीं भेजा जा सकता।"),
    ("A chat shared with other teams cannot take a scheduled message.", "他のチームと共有しているチャットには予約メッセージを送れません。", "Un chat compartido con otros equipos no admite mensajes programados.", "Une discussion partagée avec d'autres équipes n'accepte pas de message programmé.", "与其他团队共享的聊天不能接收定时消息。", "لا يمكن إرسال رسالة مجدولة إلى محادثة مشتركة مع فرق أخرى.", "दूसरी टीमों के साथ साझा चैट में निर्धारित संदेश नहीं भेजा जा सकता।"),
    ("That chat is archived, so nothing can be posted in it.", "そのチャットはアーカイブされているため、投稿できません。", "Ese chat está archivado, así que no se puede publicar en él.", "Cette discussion est archivée : rien ne peut y être publié.", "该聊天已归档，无法在其中发布内容。", "هذه المحادثة مؤرشفة، لذا لا يمكن النشر فيها.", "वह चैट आर्काइव है, इसलिए उसमें कुछ पोस्ट नहीं हो सकता।"),
    ("A report can be posted in a group chat or a project chat.", "レポートはグループチャットかプロジェクトチャットに投稿できます。", "Un informe puede publicarse en un chat de grupo o de proyecto.", "Un rapport peut être publié dans une discussion de groupe ou de projet.", "报告只能发布到群聊或项目聊天。", "يمكن نشر التقرير في محادثة جماعية أو محادثة مشروع.", "रिपोर्ट ग्रुप चैट या प्रोजेक्ट चैट में पोस्ट हो सकती है।"),
    ("Anyone on the team can join a public chat later and read the reports already in it. Post it in a private chat instead.", "公開チャットは後からチームの誰でも参加して過去のレポートを読めます。非公開チャットに投稿してください。", "Cualquiera del equipo puede unirse luego a un chat público y leer sus informes. Publícalo en un chat privado.", "Toute l'équipe peut rejoindre plus tard une discussion publique et lire ses rapports. Publiez-le en privé.", "团队任何人日后都能加入公开聊天并查看已有报告。请改为发布到私密聊天。", "يمكن لأي عضو في الفريق الانضمام لاحقًا إلى محادثة عامة وقراءة تقاريرها. انشره في محادثة خاصة.", "टीम का कोई भी बाद में सार्वजनिक चैट से जुड़कर पुरानी रिपोर्ट पढ़ सकता है। इसे निजी चैट में पोस्ट करें।"),
    ("A chat shared with other teams cannot take a scheduled report.", "他のチームと共有しているチャットには定期レポートを投稿できません。", "Un chat compartido con otros equipos no admite informes programados.", "Une discussion partagée avec d'autres équipes n'accepte pas de rapport programmé.", "与其他团队共享的聊天不能接收定时报告。", "لا يمكن نشر تقرير مجدول في محادثة مشتركة مع فرق أخرى.", "दूसरी टीमों के साथ साझा चैट में निर्धारित रिपोर्ट पोस्ट नहीं हो सकती।"),
    ("A skill report is written from your own skills and data, so it can only be posted in a chat only you are in. Pick a chat with just you, or send it to your Inbox.", "スキルのレポートはあなたのスキルとデータから作るため、あなただけのチャットにしか投稿できません。そのチャットか受信トレイを選んでください。", "El informe de una skill usa tus datos: solo puede publicarse en un chat donde estés solo tú. Elige uno o tu bandeja de entrada.", "Un rapport de skill vient de vos données : seulement dans une discussion où vous êtes seul, ou la boîte de réception.", "技能报告基于你自己的技能和数据，只能发布到仅有你的聊天。请选择这样的聊天或收件箱。", "تقرير المهارة مبني على بياناتك، فلا يُنشر إلا في محادثة أنت وحدك فيها. اخترها أو أرسله إلى صندوق الوارد.", "स्किल रिपोर्ट आपके डेटा से बनती है, इसलिए सिर्फ़ केवल आपकी चैट में पोस्ट हो सकती है। वह चैट या इनबॉक्स चुनें।"),
    ("This report is about you (your tasks, to-dos and calendar), so it goes to your Inbox or to a chat only you are in. Project and milestone updates can be posted in a chat of the project's people.", "このレポートはあなたの情報のため、受信トレイかあなただけのチャットに届きます。プロジェクトやマイルストーンの更新はプロジェクトのチャットに投稿できます。", "Este informe trata de ti: va a tu bandeja o a un chat solo tuyo. Las novedades de proyectos e hitos pueden publicarse en un chat del proyecto.", "Ce rapport vous concerne : boîte de réception ou discussion à vous seul. Les points de projet et de jalon peuvent aller dans une discussion du projet.", "此报告关于你本人，只会发到收件箱或仅有你的聊天。项目和里程碑动态可以发布到项目成员的聊天。", "هذا التقرير عنك، فيذهب إلى صندوق الوارد أو محادثة لك وحدك. تحديثات المشروع والمعالم يمكن نشرها في محادثة المشروع.", "यह रिपोर्ट आपके बारे में है, इसलिए इनबॉक्स या केवल आपकी चैट में जाती है। प्रोजेक्ट व माइलस्टोन अपडेट प्रोजेक्ट की चैट में जा सकते हैं।"),
    ("This report needs a project or a milestone of this team.", "このレポートには、このチームのプロジェクトかマイルストーンが必要です。", "Este informe necesita un proyecto o un hito de este equipo.", "Ce rapport a besoin d'un projet ou d'un jalon de cette équipe.", "此报告需要本团队的一个项目或里程碑。", "يحتاج هذا التقرير إلى مشروع أو معلم في هذا الفريق.", "इस रिपोर्ट को इस टीम का प्रोजेक्ट या माइलस्टोन चाहिए।"),
    ("Not everyone in that chat is on the team, so not everyone could read a team report. Post it in a chat of team members only.", "そのチャットにはチーム外の人がいるため、チームレポートを全員は読めません。チームメンバーだけのチャットに投稿してください。", "No todos en ese chat son del equipo, así que no todos podrían leerlo. Publícalo en un chat solo de miembros del equipo.", "Certains membres de cette discussion ne sont pas dans l'équipe. Publiez-le dans une discussion réservée à l'équipe.", "该聊天中有人不在团队内，无法人人阅读团队报告。请发布到仅含团队成员的聊天。", "ليس كل من في المحادثة ضمن الفريق. انشره في محادثة لأعضاء الفريق فقط.", "उस चैट में सभी टीम के सदस्य नहीं हैं। इसे केवल टीम सदस्यों की चैट में पोस्ट करें।"),
    ("Not everyone who reads that chat is in the group chat you picked, so not everyone could read its report. Pick a chat all of them are in, or post it in a chat only you are in.", "そのチャットの全員が、選んだグループチャットに参加しているわけではありません。全員が参加しているチャットか、あなただけのチャットを選んでください。", "No todos los que leen ese chat están en el grupo elegido. Elige un chat en el que estén todos, o uno solo tuyo.", "Certains lecteurs ne sont pas dans le groupe choisi. Choisissez une discussion où ils sont tous, ou une à vous seul.", "该聊天并非所有读者都在所选群聊中。请选择他们都在的聊天，或仅有你的聊天。", "ليس كل القراء في المجموعة المختارة. اختر محادثة يوجدون فيها جميعًا أو محادثة لك وحدك.", "उस चैट के सभी पाठक चुनी गई ग्रुप चैट में नहीं हैं। ऐसी चैट चुनें जिसमें सब हों, या केवल आपकी चैट।"),
    ("Not everyone in that chat is on the project, so not everyone could read its report. Post it in the project's own chat, or in a chat of project members only.", "そのチャットにはプロジェクト外の人がいるため、全員はレポートを読めません。プロジェクトのチャットか、メンバーだけのチャットに投稿してください。", "No todos en ese chat están en el proyecto. Publícalo en el chat del proyecto o en uno solo de sus miembros.", "Certains ne sont pas sur le projet. Publiez dans la discussion du projet, ou dans une réservée à ses membres.", "该聊天中有人不在项目内。请发布到项目自己的聊天，或仅含项目成员的聊天。", "ليس كل من في المحادثة ضمن المشروع. انشره في محادثة المشروع أو محادثة لأعضائه فقط.", "उस चैट में सभी प्रोजेक्ट में नहीं हैं। प्रोजेक्ट की चैट या केवल सदस्यों की चैट में पोस्ट करें।"),
    ("The place chosen for the dashboard note was not found.", "ダッシュボードのノートの保存先が見つかりません。", "No se encontró el lugar elegido para la nota del panel.", "L'emplacement choisi pour la note du tableau de bord est introuvable.", "未找到为看板笔记选择的位置。", "لم يُعثر على المكان المختار لملاحظة لوحة المعلومات.", "डैशबोर्ड नोट के लिए चुनी गई जगह नहीं मिली।"),
    ("Too many people can read that place to check them all. Pick a smaller place.", "その保存先は閲覧できる人が多すぎて確認できません。より小さい場所を選んでください。", "Demasiadas personas pueden leer ese lugar para comprobarlas. Elige uno más pequeño.", "Trop de personnes peuvent lire cet emplacement pour toutes les vérifier. Choisissez-en un plus petit.", "能查看该位置的人太多，无法逐一核对。请选择范围更小的位置。", "عدد من يمكنهم قراءة ذلك المكان أكبر من أن يُفحص. اختر مكانًا أصغر.", "उस जगह को पढ़ सकने वाले इतने अधिक हैं कि सबकी जाँच नहीं हो सकती। छोटी जगह चुनें।"),
    ("Not everyone who reads that chat can open the dashboard note. Share the note with them, or pick a chat of people who can open it.", "そのチャットの全員がダッシュボードのノートを開けるわけではありません。ノートを共有するか、開ける人のチャットを選んでください。", "No todos en ese chat pueden abrir la nota del panel. Compártela con ellos o elige un chat de quienes puedan abrirla.", "Tous ne peuvent pas ouvrir la note. Partagez-la, ou choisissez une discussion de personnes qui le peuvent.", "该聊天中并非所有人都能打开看板笔记。请向他们共享笔记，或选择能打开它的人的聊天。", "لا يستطيع كل من في المحادثة فتح الملاحظة. شاركها معهم أو اختر محادثة من يمكنهم فتحها.", "उस चैट में हर कोई नोट नहीं खोल सकता। उनके साथ नोट साझा करें, या खोल सकने वालों की चैट चुनें।"),
    ("Write the message to send.", "送信するメッセージを入力してください。", "Escribe el mensaje que quieres enviar.", "Écrivez le message à envoyer.", "请填写要发送的消息。", "اكتب الرسالة المراد إرسالها.", "भेजने के लिए संदेश लिखें।"),
    ("The message could not be read. Write it again in the editor.", "メッセージを読み取れません。エディタでもう一度入力してください。", "No se pudo leer el mensaje. Escríbelo de nuevo en el editor.", "Le message n'a pas pu être lu. Réécrivez-le dans l'éditeur.", "无法读取消息。请在编辑器中重新填写。", "تعذرت قراءة الرسالة. اكتبها مجددًا في المحرر.", "संदेश पढ़ा नहीं जा सका। उसे एडिटर में फिर लिखें।"),
    ("A scheduled message cannot carry images or files. Remove them and save again.", "予約メッセージに画像やファイルは添付できません。削除して保存し直してください。", "Un mensaje programado no puede llevar imágenes ni archivos. Quítalos y guarda de nuevo.", "Un message programmé ne peut pas contenir d'images ni de fichiers. Retirez-les et enregistrez.", "定时消息不能包含图片或文件。请移除后重新保存。", "لا يمكن أن تحتوي الرسالة المجدولة على صور أو ملفات. أزلها واحفظ مجددًا.", "निर्धारित संदेश में चित्र या फ़ाइलें नहीं हो सकतीं। उन्हें हटाकर फिर सहेजें।"),
    ("The message is too long. Shorten it, or split it into two schedules.", "メッセージが長すぎます。短くするか、2つのスケジュールに分けてください。", "El mensaje es demasiado largo. Acórtalo o divídelo en dos programaciones.", "Le message est trop long. Raccourcissez-le ou répartissez-le sur deux planifications.", "消息过长。请缩短，或拆分为两个定时任务。", "الرسالة طويلة جدًا. اختصرها أو قسّمها على جدولين.", "संदेश बहुत लंबा है। इसे छोटा करें, या दो शेड्यूल में बाँटें।"),
    ("That group chat is not available for this report: you and everyone who reads the report must be in it.", "このレポートではそのグループチャットを使えません。あなたとレポートを読む全員が参加している必要があります。", "Ese chat de grupo no sirve para este informe: tú y todos sus lectores debéis estar en él.", "Cette discussion de groupe n'est pas utilisable : vous et tous les lecteurs du rapport devez en faire partie.", "此报告无法使用该群聊：你和所有报告读者都必须在其中。", "لا يمكن استخدام هذه المحادثة: يجب أن تكون أنت وكل من يقرأ التقرير فيها.", "यह ग्रुप चैट इस रिपोर्ट के लिए उपलब्ध नहीं: आप और रिपोर्ट पढ़ने वाले सभी उसमें होने चाहिए।"),
    ("This report is for people on the team only.", "このレポートはチームのメンバー専用です。", "Este informe es solo para personas del equipo.", "Ce rapport est réservé aux membres de l'équipe.", "此报告仅供团队成员查看。", "هذا التقرير لأعضاء الفريق فقط.", "यह रिपोर्ट सिर्फ़ टीम के लोगों के लिए है।"),
    ("This report needs a project: choose one in the schedule.", "このレポートにはプロジェクトが必要です。スケジュールで選んでください。", "Este informe necesita un proyecto: elige uno en la programación.", "Ce rapport a besoin d'un projet : choisissez-en un dans la planification.", "此报告需要一个项目：请在定时任务中选择。", "يحتاج هذا التقرير إلى مشروع: اختر واحدًا في الجدول.", "इस रिपोर्ट को प्रोजेक्ट चाहिए: शेड्यूल में एक चुनें।"),
    ("This report needs a milestone: choose one in the schedule.", "このレポートにはマイルストーンが必要です。スケジュールで選んでください。", "Este informe necesita un hito: elige uno en la programación.", "Ce rapport a besoin d'un jalon : choisissez-en un dans la planification.", "此报告需要一个里程碑：请在定时任务中选择。", "يحتاج هذا التقرير إلى معلم: اختر واحدًا في الجدول.", "इस रिपोर्ट को माइलस्टोन चाहिए: शेड्यूल में एक चुनें।"),
    ("This dashboard needs a project: choose one in the schedule.", "このダッシュボードにはプロジェクトが必要です。スケジュールで選んでください。", "Este panel necesita un proyecto: elige uno en la programación.", "Ce tableau de bord a besoin d'un projet : choisissez-en un dans la planification.", "此看板需要一个项目：请在定时任务中选择。", "تحتاج هذه اللوحة إلى مشروع: اختر واحدًا في الجدول.", "इस डैशबोर्ड को प्रोजेक्ट चाहिए: शेड्यूल में एक चुनें।"),
    ("This dashboard needs a milestone: choose one in the schedule.", "このダッシュボードにはマイルストーンが必要です。スケジュールで選んでください。", "Este panel necesita un hito: elige uno en la programación.", "Ce tableau de bord a besoin d'un jalon : choisissez-en un dans la planification.", "此看板需要一个里程碑：请在定时任务中选择。", "تحتاج هذه اللوحة إلى معلم: اختر واحدًا في الجدول.", "इस डैशबोर्ड को माइलस्टोन चाहिए: शेड्यूल में एक चुनें।"),
    ("A dashboard made by a skill shows your own view of your data, so only you may read it. Save it in My notes or an unshared folder of yours, and do not share the page.", "スキルのダッシュボードはあなたの視点のデータのため、あなただけが読めます。マイノートか共有していないフォルダに保存し、ページは共有しないでください。", "El panel de una skill muestra tus datos: solo tú puedes leerlo. Guárdalo en Mis notas o una carpeta no compartida.", "Un tableau de bord de skill montre vos données : vous seul pouvez le lire. Gardez-le dans un dossier non partagé.", "技能生成的看板展示你的数据视图，只有你能阅读。请保存到“我的笔记”或未共享的文件夹，且不要共享页面。", "لوحة المهارة تعرض بياناتك، فلا يقرؤها غيرك. احفظها في ملاحظاتي أو مجلد غير مشترك ولا تشاركها.", "स्किल का डैशबोर्ड आपका डेटा दिखाता है, इसलिए केवल आप पढ़ सकते हैं। इसे अपने निजी फ़ोल्डर में रखें, साझा न करें।"),
    ("Not everyone who can read the place you chose for this page is on that project, so not everyone could open what it shows. Save it in a place only the project's people read.", "保存先を読める人の中にプロジェクト外の人がいます。プロジェクトのメンバーだけが読める場所に保存してください。", "No todos los que leen ese lugar están en el proyecto. Guárdalo donde solo lea la gente del proyecto.", "Certains lecteurs de cet emplacement ne sont pas sur le projet. Enregistrez là où seul le projet lit.", "能查看该位置的人并非都在项目内。请保存到只有项目成员可读的位置。", "ليس كل قراء ذلك المكان ضمن المشروع. احفظها في مكان لا يقرؤه إلا أعضاء المشروع.", "उस जगह को पढ़ने वाले सभी प्रोजेक्ट में नहीं हैं। इसे ऐसी जगह रखें जिसे केवल प्रोजेक्ट के लोग पढ़ें।"),
    ("The dashboard note was deleted or you can no longer open it. This schedule is paused: resume it to make a new note, or delete the schedule.", "ダッシュボードのノートが削除されたか開けません。スケジュールは一時停止中です。再開して新しいノートを作るか、削除してください。", "La nota del panel se eliminó o ya no puedes abrirla. Programación en pausa: reanúdala para crear otra o elimínala.", "La note a été supprimée ou n'est plus accessible. Planification en pause : reprenez-la ou supprimez-la.", "看板笔记已删除或你无法打开。定时任务已暂停：恢复以新建笔记，或删除任务。", "حُذفت ملاحظة اللوحة أو لم يعد بإمكانك فتحها. الجدول متوقف: استأنفه لإنشاء ملاحظة جديدة أو احذفه.", "डैशबोर्ड नोट हटा दिया गया या आप उसे खोल नहीं सकते। शेड्यूल रुका है: नया नोट बनाने के लिए चालू करें, या हटाएँ।"),
    ("The page was not saved.", "ページは保存されませんでした。", "La página no se guardó.", "La page n'a pas été enregistrée.", "页面未保存。", "لم تُحفظ الصفحة.", "पेज सहेजा नहीं गया।"),
    ("Your AI credits ran out before the page was finished, so it was not changed.", "ページが完成する前にAIクレジットがなくなったため、変更していません。", "Tus créditos de IA se agotaron antes de terminar la página, así que no se cambió.", "Vos crédits IA se sont épuisés avant la fin : la page n'a pas été modifiée.", "页面完成前 AI 点数已用完，因此未更改页面。", "نفد رصيدك قبل اكتمال الصفحة، لذا لم تتغير.", "पेज पूरा होने से पहले AI क्रेडिट खत्म हो गए, इसलिए पेज नहीं बदला।"),
    ("The skill gave no answer. The page was not changed.", "スキルから回答がありませんでした。ページは変更していません。", "La skill no respondió. La página no se cambió.", "La skill n'a pas répondu. La page n'a pas été modifiée.", "技能没有给出回答。页面未更改。", "لم تُعطِ المهارة إجابة. لم تتغير الصفحة.", "स्किल ने कोई जवाब नहीं दिया। पेज नहीं बदला।"),
    ("The skill's answer is not a dashboard (it has no data). The page was not changed.", "スキルの回答はダッシュボードではありません(データがありません)。ページは変更していません。", "La respuesta de la skill no es un panel (no tiene datos). La página no se cambió.", "La réponse de la skill n'est pas un tableau de bord (aucune donnée). Page non modifiée.", "技能的回答不是看板（没有数据）。页面未更改。", "إجابة المهارة ليست لوحة معلومات (لا بيانات فيها). لم تتغير الصفحة.", "स्किल का जवाब डैशबोर्ड नहीं है (उसमें डेटा नहीं)। पेज नहीं बदला।"),
    ("The skill's answer is not valid dashboard data. The page was not changed.", "スキルの回答はダッシュボードのデータとして正しくありません。ページは変更していません。", "La respuesta de la skill no son datos de panel válidos. La página no se cambió.", "La réponse de la skill n'est pas une donnée de tableau de bord valide. Page non modifiée.", "技能的回答不是有效的看板数据。页面未更改。", "إجابة المهارة ليست بيانات لوحة صالحة. لم تتغير الصفحة.", "स्किल का जवाब मान्य डैशबोर्ड डेटा नहीं है। पेज नहीं बदला।"),
    ("The skill's answer has nothing to put on a page (no numbers and no lists). The page was not changed.", "スキルの回答にページに載せる内容がありません(数値も一覧もありません)。ページは変更していません。", "La respuesta de la skill no tiene nada que mostrar (ni cifras ni listas). La página no se cambió.", "La réponse de la skill n'a rien à afficher (ni chiffres ni listes). Page non modifiée.", "技能的回答没有可放到页面上的内容（没有数字或列表）。页面未更改。", "لا شيء في إجابة المهارة يُعرض (لا أرقام ولا قوائم). لم تتغير الصفحة.", "स्किल के जवाब में पेज पर रखने को कुछ नहीं (न आँकड़े, न सूचियाँ)। पेज नहीं बदला।"),
    ("Skills are switched off right now, so this schedule did not run.", "現在スキルが無効のため、このスケジュールは実行されませんでした。", "Las skills están desactivadas ahora, así que esta programación no se ejecutó.", "Les skills sont désactivées : cette planification n'a pas été exécutée.", "技能目前已关闭，因此此定时任务未运行。", "المهارات متوقفة الآن، لذا لم يعمل هذا الجدول.", "स्किल अभी बंद हैं, इसलिए यह शेड्यूल नहीं चला।"),
    ("That skill is no longer available to you, so this schedule did not run.", "そのスキルは利用できなくなったため、このスケジュールは実行されませんでした。", "Esa skill ya no está disponible para ti, así que esta programación no se ejecutó.", "Cette skill ne vous est plus accessible : la planification n'a pas été exécutée.", "你已无法使用该技能，因此此定时任务未运行。", "لم تعد المهارة متاحة لك، لذا لم يعمل هذا الجدول.", "वह स्किल अब आपके लिए उपलब्ध नहीं, इसलिए यह शेड्यूल नहीं चला।"),
    ("This skill needs your confirmation first (a new version by an outside author, or a copy of an outside or harmful skill), so this schedule did not run. Open the skill in Genos, read it and confirm it.", "このスキルは先に確認が必要なため(外部作者の新版、または外部や有害なスキルのコピー)、実行されませんでした。Genosで開いて読み、確認してください。", "Esta skill necesita tu confirmación, así que la programación no se ejecutó. Ábrela en Genos, léela y confírmala.", "Cette skill doit d'abord être confirmée : planification non exécutée. Ouvrez-la dans Genos, lisez-la et confirmez.", "此技能需要先经你确认，因此定时任务未运行。请在 Genos 中打开、阅读并确认。", "تحتاج هذه المهارة إلى تأكيدك أولًا، لذا لم يعمل الجدول. افتحها في Genos واقرأها وأكّدها.", "इस स्किल को पहले आपकी पुष्टि चाहिए, इसलिए शेड्यूल नहीं चला। इसे Genos में खोलें, पढ़ें और पुष्टि करें।"),
)

# Sentences with a part that varies: (English pattern, translations with `{0}`...).
_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(r'The name is too long: at most (\d+) characters\.'),
        ("名前が長すぎます。{0}文字以内にしてください。", "El nombre es demasiado largo: máximo {0} caracteres.", "Le nom est trop long : {0} caractères au maximum.", "名称过长：最多 {0} 个字符。", "الاسم طويل جدًا: الحد الأقصى {0} حرفًا.", "नाम बहुत लंबा है: अधिकतम {0} अक्षर।"),
    ),
    (
        re.compile(r"""You already have a schedule called ['\"](.*)['\"] \([^()]*\)\. Pick a different name\."""),
        ("「{0}」という名前のスケジュールがすでにあります。別の名前にしてください。", "Ya tienes una programación llamada «{0}». Elige otro nombre.", "Vous avez déjà une planification nommée « {0} ». Choisissez un autre nom.", "你已有名为“{0}”的日程。请换一个名称。", "لديك بالفعل جدولة باسم «{0}». اختر اسمًا آخر.", "“{0}” नाम का शेड्यूल पहले से है। कोई दूसरा नाम चुनें।"),
    ),
    (
        re.compile(r"""You already have ['\"](.*)['\"] (?:every|on the|once,) .*, which does the same thing\."""),
        ("「{0}」が同じ内容と時刻ですでにあります。", "Ya tienes «{0}», que hace lo mismo a la misma hora.", "Vous avez déjà « {0} », qui fait la même chose à la même heure.", "你已有“{0}”，它在同一时间做同样的事。", "لديك بالفعل «{0}» التي تفعل الشيء نفسه في الوقت نفسه.", "“{0}” पहले से है, जो इसी समय यही काम करता है।"),
    ),
    (
        re.compile(r'This schedule ran a moment ago\. Try again in (\d+) seconds\.'),
        ("実行したばかりです。{0}秒後にもう一度お試しください。", "Se ejecutó hace un momento. Inténtalo en {0} segundos.", "Elle vient d'être exécutée. Réessayez dans {0} secondes.", "刚刚运行过。请 {0} 秒后再试。", "شُغّلت قبل لحظات. حاول بعد {0} ثانية.", "यह अभी-अभी चला है। {0} सेकंड में कोशिश करें।"),
    ),
    (
        re.compile(r'This report uses AI each time it runs, and you have already run it by hand (\d+) times today\. .*'),
        ("このレポートは毎回AIを使います。今日の手動実行は{0}回に達しました。予定どおりには実行されます。AIの文章をオフにすれば何回でも実行できます。", "Este informe usa IA y hoy ya lo ejecutaste a mano {0} veces. Seguirá según su horario. Desactiva sus frases de IA para ejecutarlo más.", "Ce rapport utilise l'IA et vous l'avez déjà lancé {0} fois aujourd'hui. Il reste planifié. Désactivez ses phrases IA pour le lancer à volonté.", "该报告每次运行都使用 AI，你今天已手动运行 {0} 次。它仍会按计划运行。关闭 AI 语句后可任意运行。", "يستخدم هذا التقرير الذكاء الاصطناعي، وقد شغّلته يدويًا {0} مرات اليوم. سيعمل في موعده. أوقف جُمل الذكاء الاصطناعي لتشغيله متى شئت.", "यह रिपोर्ट हर बार AI लगाती है और आज आप इसे {0} बार खुद चला चुके हैं। यह तय समय पर चलेगी। AI वाक्य बंद करके जितनी बार चाहें चलाएँ।"),
    ),
    (
        re.compile(r'You have run schedules by hand (\d+) times this hour\. .*'),
        ("この1時間の手動実行が{0}回に達しました。次の時間にお試しください。予定の時刻には実行されます。", "Has ejecutado a mano {0} veces en esta hora. Inténtalo la próxima hora. Seguirán a su horario.", "Vous avez lancé {0} exécutions manuelles cette heure. Réessayez l'heure suivante. Les horaires prévus restent.", "本小时内你已手动运行 {0} 次。请下一小时再试。日程仍按时运行。", "شغّلت الجدولات يدويًا {0} مرة هذه الساعة. حاول الساعة القادمة. ستعمل في مواعيدها.", "इस घंटे आप {0} बार खुद शेड्यूल चला चुके हैं। अगले घंटे कोशिश करें। वे तय समय पर चलते रहेंगे।"),
    ),
    (
        re.compile(r'This schedule is still marked as running: a run that started at (\d\d:\d\d) has not finished\. You can run it again at (\d\d:\d\d)\.'),
        ("{0}に始まった実行がまだ終わっていない扱いです。{1}に再実行できます。", "La ejecución iniciada a las {0} no ha terminado. Podrás ejecutarla de nuevo a las {1}.", "L'exécution commencée à {0} n'est pas terminée. Vous pourrez la relancer à {1}.", "{0} 开始的运行尚未结束。{1} 起可再次运行。", "التشغيل الذي بدأ في {0} لم ينتهِ. يمكنك تشغيلها مجددًا في {1}.", "{0} पर शुरू हुआ रन पूरा नहीं हुआ। आप इसे {1} पर फिर चला सकते हैं।"),
    ),
    (
        re.compile(r'This schedule is running: a run that started at (\d\d:\d\d) has not finished\. .*'),
        ("{0}に始まった実行が続いています。終わるとレポートがInbox(またはチャット)に届きます。止まった場合は約1分後に再実行できます。", "La ejecución de las {0} sigue en curso. El informe llegará a tu Inbox (o al chat). Si se detuvo, repítela en un minuto.", "L'exécution de {0} est en cours. Le rapport arrivera dans votre Inbox (ou la discussion). Si elle s'est arrêtée, relancez dans une minute.", "{0} 开始的运行仍在进行。完成后报告会发到你的 Inbox（或聊天）。如已中断，约一分钟后可重试。", "التشغيل الذي بدأ في {0} مستمر. سيصل التقرير إلى Inbox (أو المحادثة). إن توقف، أعد المحاولة بعد دقيقة.", "{0} पर शुरू हुआ रन जारी है। रिपोर्ट आपके Inbox (या चैट) में आएगी। अगर रुक गया हो तो एक मिनट बाद फिर चलाएँ।"),
    ),
    (
        re.compile(r'Install `/([^`]+)` from Team skills first, then run it\.'),
        ("先にTeam skillsから `/{0}` をインストールしてください。", "Primero instala `/{0}` desde Team skills.", "Installez d'abord `/{0}` depuis Team skills.", "请先从 Team skills 安装 `/{0}`。", "ثبّت `/{0}` من Team skills أولًا.", "पहले Team skills से `/{0}` इंस्टॉल करें।"),
    ),
    (
        re.compile(r'Install `/([^`]+)` from the Genos Hub first, then run it\.'),
        ("先にGenos Hubから `/{0}` をインストールしてください。", "Primero instala `/{0}` desde Genos Hub.", "Installez d'abord `/{0}` depuis le Genos Hub.", "请先从 Genos Hub 安装 `/{0}`。", "ثبّت `/{0}` من Genos Hub أولًا.", "पहले Genos Hub से `/{0}` इंस्टॉल करें।"),
    ),
    (
        re.compile(r'`input` is too long: at most (\d+) characters\.'),
        ("スキルへの入力が長すぎます。{0}文字以内にしてください。", "El texto para la skill es demasiado largo: máximo {0} caracteres.", "La saisie pour la compétence est trop longue : {0} caractères au maximum.", "给技能的输入过长：最多 {0} 个字符。", "النص المُدخل للمهارة طويل جدًا: الحد الأقصى {0} حرفًا.", "स्किल के लिए लिखा पाठ बहुत लंबा है: अधिकतम {0} अक्षर।"),
    ),
    (
        re.compile(r'You can keep (\d+) dashboard schedules, and you have that many\. .*'),
        ("ダッシュボードのスケジュールは{0}件までです。不要なものを削除してください。", "Puedes tener {0} programaciones de panel y ya las tienes. Elimina una que no necesites.", "Vous pouvez avoir {0} planifications de tableau de bord et vous les avez. Supprimez-en une.", "看板日程最多 {0} 个，你已达上限。请先删除一个不需要的。", "يمكنك الاحتفاظ بـ {0} من جدولات اللوحات وقد بلغتها. احذف واحدة لا تحتاجها.", "डैशबोर्ड शेड्यूल {0} तक रख सकते हैं और उतने हो चुके हैं। पहले कोई बेकार शेड्यूल हटाएँ।"),
    ),
    (
        re.compile(r'.*Dashboards are saved as HTML notes, so this report needs a Core plan\.'),
        ("ダッシュボードはHTMLノートとして保存するため、Coreプラン以上が必要です。", "Los paneles se guardan como notas HTML, así que este informe necesita el plan Core.", "Les tableaux de bord sont des notes HTML : ce rapport nécessite l'offre Core.", "看板以 HTML 笔记保存，因此该报告需要 Core 套餐。", "تُحفظ اللوحات كملاحظات HTML، لذا يحتاج هذا التقرير إلى خطة Core.", "डैशबोर्ड HTML नोट के रूप में सहेजे जाते हैं, इसलिए इस रिपोर्ट को Core प्लान चाहिए।"),
    ),
    (
        re.compile(r'HTML notes are a Core plan feature.*'),
        ("HTMLノートはCoreプランの機能のため、ページは保存されませんでした。", "Las notas HTML son del plan Core, así que la página no se guardó.", "Les notes HTML relèvent de l'offre Core : la page n'a pas été enregistrée.", "HTML 笔记是 Core 套餐功能，页面未保存。", "ملاحظات HTML ميزة في خطة Core، لذا لم تُحفظ الصفحة.", "HTML नोट Core प्लान की सुविधा है, इसलिए पेज सहेजा नहीं गया।"),
    ),
    (
        re.compile(r'Your HTML pages use (.+?) of your (.+?) storage, so this page was not saved\..*'),
        ("HTMLの保存容量が足りず({0} / {1})、ページは保存されませんでした。不要なHTMLノートを削除してください。", "Almacenamiento HTML: {0} de {1}. La página no se guardó. Elimina notas HTML que no necesites.", "Stockage HTML : {0} sur {1}. Page non enregistrée. Supprimez des notes HTML inutiles.", "HTML 存储空间不足（{0} / {1}），页面未保存。请删除不需要的 HTML 笔记。", "مساحة HTML: ‏{0} من {1}. لم تُحفظ الصفحة. احذف ملاحظات HTML التي لا تحتاجها.", "HTML स्टोरेज {1} में से {0} भरा है, पेज सहेजा नहीं गया। बेकार HTML नोट हटाएँ।"),
    ),
    (
        re.compile(r'You have saved (\d+) HTML pages this hour, .*? Try again in about (\d+) minutes.*'),
        ("この1時間のHTMLページ保存が上限の{0}件です。約{1}分後にもう一度お試しください。", "Ya guardaste {0} páginas HTML esta hora, el límite de tu plan. Inténtalo en unos {1} minutos.", "{0} pages HTML enregistrées cette heure, la limite de votre offre. Réessayez dans environ {1} minutes.", "本小时已保存 {0} 个 HTML 页面，达到套餐上限。请约 {1} 分钟后再试。", "حفظت {0} صفحة HTML هذه الساعة، وهو حد خطتك. حاول بعد {1} دقيقة تقريبًا.", "इस घंटे {0} HTML पेज सहेजे जा चुके हैं, जो प्लान की सीमा है। लगभग {1} मिनट बाद कोशिश करें।"),
    ),
    (
        re.compile(r"""The page is [\d,]+ bytes and your plan's limit is [\d,]+ bytes \((\d+) KB\) per page\..*"""),
        ("ページがプランの上限({0} KB)を超えたため、保存されませんでした。", "La página supera el límite de tu plan ({0} KB), así que no se guardó.", "La page dépasse la limite de votre offre ({0} Ko) : elle n'a pas été enregistrée.", "页面超过套餐上限（{0} KB），未保存。", "تتجاوز الصفحة حد خطتك ({0} كيلوبايت)، لذا لم تُحفظ.", "पेज आपके प्लान की सीमा ({0} KB) से बड़ा है, इसलिए सहेजा नहीं गया।"),
    ),
    (
        re.compile(r"""You've created all (\d+) notes for this month\..*"""),
        ("今月のノート作成数が上限の{0}件に達しました。プランをアップグレードしてください。", "Ya creaste las {0} notas de este mes. Mejora tu plan para continuar.", "Vous avez créé les {0} notes de ce mois. Passez à une offre supérieure.", "本月的 {0} 条笔记额度已用完。请升级套餐。", "استنفدت ملاحظات هذا الشهر ({0}). رقِّ خطتك للمتابعة.", "इस महीने के सभी {0} नोट बन चुके हैं। आगे के लिए प्लान अपग्रेड करें।"),
    ),
    (
        re.compile(r'Not authorized to edit note \d+\..*'),
        ("ダッシュボードのノートを編集する権限がないため、保存されませんでした。", "No tienes permiso para editar la nota del panel, así que no se guardó.", "Vous ne pouvez pas modifier la note du tableau de bord : rien n'a été enregistré.", "你无权编辑看板笔记，未保存。", "ليس لديك إذن لتعديل ملاحظة اللوحة، لذا لم تُحفظ.", "डैशबोर्ड नोट बदलने की अनुमति नहीं है, इसलिए सहेजा नहीं गया।"),
    ),
    (
        re.compile(r'Failed to save the page \(ref ([^)]+)\)\..*'),
        ("ページを保存できませんでした(参照 {0})。", "No se pudo guardar la página (ref. {0}).", "Échec de l'enregistrement de la page (réf. {0}).", "页面保存失败（编号 {0}）。", "تعذر حفظ الصفحة (المرجع {0}).", "पेज सहेजा नहीं जा सका (ref {0})।"),
    ),
    (
        re.compile(r"`/([^`]+)` is not installed, so this schedule did not run\. Install it from (?:the Genos Hub|Team skills) and it runs again at its next time\."),
        ("`/{0}` が未インストールのため実行されませんでした。インストールすると次の予定時刻に実行します。", "`/{0}` no está instalada, así que no se ejecutó. Instálala y volverá a ejecutarse a su próxima hora.", "`/{0}` n'est pas installée : non exécutée. Installez-la et elle reprendra à la prochaine échéance.", "`/{0}` 未安装，因此未运行。安装后将在下次预定时间运行。", "`/{0}` غير مثبتة، لذا لم تعمل. ثبّتها لتعمل في موعدها التالي.", "`/{0}` इंस्टॉल नहीं है, इसलिए नहीं चला। इंस्टॉल करें, यह अगले समय पर चलेगा।"),
    ),
    (
        re.compile(r"Project (\d+) not found\."),
        ("プロジェクト{0}が見つかりません。", "No se encontró el proyecto {0}.", "Projet {0} introuvable.", "未找到项目 {0}。", "لم يُعثر على المشروع {0}.", "प्रोजेक्ट {0} नहीं मिला।"),
    ),
    (
        re.compile(r"Milestone (\d+) not found\."),
        ("マイルストーン{0}が見つかりません。", "No se encontró el hito {0}.", "Jalon {0} introuvable.", "未找到里程碑 {0}。", "لم يُعثر على المعلم {0}.", "माइलस्टोन {0} नहीं मिला।"),
    ),
    (
        re.compile(r"Not authorized to access project (\d+)\. You are not a member of that project\."),
        ("プロジェクト{0}にアクセスできません。あなたはそのプロジェクトのメンバーではありません。", "No puedes acceder al proyecto {0}: no eres miembro.", "Accès au projet {0} refusé : vous n'en êtes pas membre.", "无权访问项目 {0}：你不是该项目成员。", "لا يمكنك الوصول إلى المشروع {0}: لست عضوًا فيه.", "प्रोजेक्ट {0} तक पहुँच नहीं: आप उसके सदस्य नहीं हैं।"),
    ),
    (
        re.compile(r"Not authorized to access milestone (\d+)\. You are not a member of that project\."),
        ("マイルストーン{0}にアクセスできません。あなたはそのプロジェクトのメンバーではありません。", "No puedes acceder al hito {0}: no eres miembro del proyecto.", "Accès au jalon {0} refusé : vous n'êtes pas membre du projet.", "无权访问里程碑 {0}：你不是该项目成员。", "لا يمكنك الوصول إلى المعلم {0}: لست عضوًا في المشروع.", "माइलस्टोन {0} तक पहुँच नहीं: आप उस प्रोजेक्ट के सदस्य नहीं हैं।"),
    ),
)

# A skill run that could not answer says these (`schedule_strings`), also as a dashboard's error.
_SKILL_KEYS = ("failed_run", "failed_write", "failed_empty")


def translate(locale: str, english: str) -> str:
    """`english` in `locale`, or as it is when it is not a sentence listed here. An error's type
    name is said as `RUN_ERROR_SENTENCE`."""
    if _TYPE_NAME.fullmatch(english):
        english = RUN_ERROR_SENTENCE
    english = _SAME_AS.get(english, english) if locale in LOCALES[1:] else english
    if locale not in LOCALES[1:]:
        return english
    column = LOCALES.index(locale)
    for row in _ROWS:
        if row[0] == english:
            return row[column]
    for key in _SKILL_KEYS:
        if schedule_strings.words("en")[key] == english:
            return schedule_strings.words(locale)[key]
    for pattern, lines in _PATTERNS:
        if found := pattern.fullmatch(english):
            return lines[column - 1].format(*found.groups())
    return english


def say(user_id: object, english: str) -> str:
    """`english` in the language of `user_id`, for a refusal of what they asked."""
    return translate(schedule_strings.owner_locale(user_id), english)


def line(user_id: object, english: str, limit: int) -> str:
    """The error line of `user_id`'s schedule, cut to `limit` characters."""
    if not english:
        return ""
    return translate(schedule_strings.owner_locale(user_id), english)[:limit]
