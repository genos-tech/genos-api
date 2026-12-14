"""The "Start here" note: one private note for every NEW account (MIP-1555).

The owner's decision (2026-11-14): a person who signs up gets ONE personal note,
created once, that says what Genos is for and how to connect an AI app (Claude,
ChatGPT) to it. Existing accounts get nothing, and there is no backfill. This is
the single place the first-note idea from MIP-666 / MIP-1447 lives; do not add a
second onboarding mechanism next to it. (The "Genos Guide" folder, which a member
gets when they join a team, is a different thing and unchanged.)

How it fits together
--------------------
* `create_for(user)` is called after the account exists, from the email signup
  view (both the plain and the invite-token branch) and from the first-time
  OAuth sign-in. Nothing else calls it, so an existing account never gets one.
* A personal note belongs to a TEAM (the My Notes list filters by team, and a
  note nobody can list is a note nobody reads), but a new account has no team
  yet: the person makes one, or accepts an invitation, after their first
  sign-in. So the note is written now with no team, and `adopt_for_team` gives
  it the first team the person joins. That hook is `guide_notes.seed_guide_notes`,
  which both `create_starter_workspace` and `TeamMembersView` already call.
  No new column and no migration: an owned note with a title from `TITLES` is
  the marker.
* Idempotent: the user's row is locked, then an existing marker note (in any
  team, or none) means "already done". A retry, a second call or a concurrent
  signup creates nothing. A person who deletes the note is not given another:
  only the signup calls `create_for`.
* Never raises: any failure is logged (the exception type only) and swallowed,
  inside its own savepoint, so it can neither fail the signup nor poison the
  caller's transaction (the OAuth callback runs inside `transaction.atomic`).
* Not for demo visitors, project system users or reviewer accounts. (Reviewer
  accounts and system users are made without going through signup; the guards
  here are belt and braces.)

The "Connect your AI app" section is ALWAYS written (owner decision 2026-11-14): MCP OAuth is part
of the product, so the note never depends on the switch. Only the address can be unknown (no
`API_PUBLIC_BASE_URL`): then the section keeps its steps but shows no address and no command.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction

from apis.request_id import describe_exception
from origin.models.common.user_models import CustomUser
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.services import mcp_oauth
from origin.views.utils.note_version import snapshot_note_version

logger = logging.getLogger(__name__)

NOTE_TYPE_PERSONAL = 1
ROLE_OWNER = 1

DEFAULT_LOCALE = "en"

# One entry per frontend locale. Menu names are the ones the app shows in that
# language (Settings > Developer > Connected apps), taken from the frontend
# dictionaries. Anthropic's own screens are described generically on purpose:
# their labels are Anthropic's to change.
# Genos in Claude's connector directory (a Community connector, published 2026-12-14, MIP-3261).
# The main way to connect claude.ai; the custom connector address is the fallback.
CLAUDE_DIRECTORY_URL = "https://claude.ai/directory/connectors/genos"

_COPY: dict[str, dict] = {
    "en": {
        "title": "Start here",
        "intro": (
            "Genos keeps your team's chat, tasks and notes in one workspace, so the "
            "work and the conversation about it stay connected."
        ),
        "bullets": [
            "Chat: talk with your team, and turn a thread into a task.",
            "Tasks: projects, milestones and boards. Each task has its own notes and discussion.",
            "Notes: private notes for yourself, and folders you share with your team.",
            "Spotlight: the AI assistant. Press Cmd-K (Ctrl-K on Windows) and ask about "
            "anything you can see.",
            "A company with many departments: once you have a team, open “Organising a large "
            "workspace: one team, many departments” in your Genos Guide folder.",
        ],
        "graph": (
            "Task graph: open it on a milestone to see when the work will finish, who carries what and what to start now."
        ),
        "graph_link": "With pictures: {link}",
        "graph_label": "The task graph",
        "h_connect": "Connect your AI app",
        "connect_intro": (
            "You can let an AI app such as Claude work in Genos as you. When you approve "
            "the connection you see what it asks for; deleting stays off unless you tick it."
        ),
        "quick_start": "Every step with pictures: {link}",
        "quick_start_label": "Quick start: Genos with Claude",
        "url_label": "Your Genos address for AI apps:",
        "url_hint": "Type it exactly as shown: no slash at the end and nothing after it.",
        "url_missing": "(ask your Genos admin for the API address; it ends in {path})",
        "h_claude": "claude.ai and Claude Desktop",
        "claude_directory_label": "Genos in the Claude directory",
        "claude_fallback": (
            "Can't find Genos, or does your organization limit the directory? Add it by address instead: open Plugins (or Customize, then Connectors), press Add, then Add custom connector, paste the address above, press Continue, then Add. Then sign in as in step 2."
        ),
        "claude_steps": [
            "Open {link} (a Community connector) and press Connect to Claude or Add, whichever the page shows.",
            "Sign in to Genos when asked, check what the app asks for, then approve.",
        ],
        "h_code": "Claude Code",
        "code_run": "Run this in a terminal:",
        "code_signin": "Then open /mcp inside Claude Code and sign in to genos.",
        "plan": "Connecting an AI app needs Genos Core or above.",
        "revoke": (
            "To end an app's access, open {menu} and revoke it. It stops working on its next request."
        ),
        "menu": "Settings > Developer > Connected apps",
    },
    "ja": {
        "title": "はじめに",
        "intro": (
            "Genos は、チームのチャット・タスク・ノートを 1 つのワークスペースにまとめ、"
            "作業とその会話をつなげたまま管理できるツールです。"
        ),
        "bullets": [
            "チャット：チームと会話し、スレッドをそのままタスクにできます。",
            "タスク：プロジェクト、マイルストーン、ボードで管理。各タスクに専用のノートとやり取りが付きます。",
            "ノート：自分だけのノートと、チームで共有するフォルダ。",
            "Spotlight：AI アシスタント。Cmd-K（Windows は Ctrl-K）で開き、見える範囲のことを質問できます。",
            "たくさんの部署がある会社：チームを作ったら、Genos ガイドフォルダの「大きなワークスペースの整え方: 1 つのチームに多くの部署」を開いてください。",
        ],
        "graph": (
            "タスクグラフ：マイルストーンから開くと、いつ終わるか、誰が何を持っているか、今すぐ着手するものがわかります。"
        ),
        "graph_link": "画像つきの説明：{link}",
        "graph_label": "タスクグラフ",
        "h_connect": "AI アプリをつなぐ",
        "connect_intro": (
            "Claude などの AI アプリに、あなたとして Genos の中で作業させることができます。"
            "接続を承認するときに要求内容が表示され、削除はチェックしない限りオフのままです。"
        ),
        "quick_start": "手順を画像つきで見る：{link}",
        "quick_start_label": "クイックスタート：Claude で Genos を使う",
        "url_label": "AI アプリ用の Genos のアドレス：",
        "url_hint": "表示のとおりに入力してください。末尾にスラッシュや「?」以降は付けません。",
        "url_missing": "（API のアドレスは管理者に確認してください。末尾は {path} です）",
        "h_claude": "claude.ai と Claude Desktop",
        "claude_directory_label": "Claude のディレクトリにある Genos",
        "claude_fallback": (
            "Genos が見つからない、または組織がディレクトリを制限している場合は、アドレスで追加します。Plugins（または Customize の Connectors）を開き、Add、Add custom connector の順に押し、上のアドレスを貼り付けて、Continue、Add の順に押します。そのあと手順 2 のようにサインインします。"
        ),
        "claude_steps": [
            "{link} を開きます（Community コネクタです）。ページに表示される Connect to Claude または Add を押します。",
            "求められたら Genos にサインインし、アプリの要求内容を確認して承認します。",
        ],
        "h_code": "Claude Code",
        "code_run": "ターミナルで次を実行します：",
        "code_signin": "続いて Claude Code で /mcp を開き、genos にサインインします。",
        "plan": "AI アプリの接続には Genos の Core 以上のプランが必要です。",
        "revoke": (
            "アプリのアクセスを終了するには、{menu} でそのアプリを取り消します。"
            "次のリクエストから使えなくなります。"
        ),
        "menu": "設定 > Developer > 接続済みアプリ",
    },
    "es": {
        "title": "Empieza aquí",
        "intro": (
            "Genos reúne el chat, las tareas y las notas de tu equipo en un solo espacio, "
            "para que el trabajo y la conversación sobre él sigan conectados."
        ),
        "bullets": [
            "Chat: habla con tu equipo y convierte un hilo en una tarea.",
            "Tareas: proyectos, hitos y tableros. Cada tarea tiene sus propias notas y conversación.",
            "Notas: notas privadas para ti y carpetas que compartes con tu equipo.",
            "Spotlight: el asistente de IA. Pulsa Cmd-K (Ctrl-K en Windows) y pregunta sobre "
            "todo lo que puedes ver.",
            "Una empresa con muchos departamentos: cuando tengas un equipo, abre «Organising a large workspace: one team, many departments» en la carpeta Genos Guide.",
        ],
        "graph": (
            "Gráfico de tareas: ábrelo en un hito para ver cuándo terminará el trabajo, quién lleva qué y qué empezar ya."
        ),
        "graph_link": "Con imágenes: {link}",
        "graph_label": "El gráfico de tareas",
        "h_connect": "Conecta tu app de IA",
        "connect_intro": (
            "Puedes dejar que una app de IA como Claude trabaje en Genos como tú. Al aprobar "
            "la conexión ves lo que pide; borrar sigue desactivado salvo que lo marques."
        ),
        "quick_start": "Todos los pasos, con imágenes: {link}",
        "quick_start_label": "Inicio rápido: Genos con Claude",
        "url_label": "Tu dirección de Genos para apps de IA:",
        "url_hint": "Escríbela tal cual: sin barra al final y sin nada después.",
        "url_missing": "(pide a tu administrador de Genos la dirección de la API; termina en {path})",
        "h_claude": "claude.ai y Claude Desktop",
        "claude_directory_label": "Genos en el directorio de Claude",
        "claude_fallback": (
            "¿No encuentras Genos, o tu organización limita el directorio? Añádelo por su dirección: abre Plugins (o Customize y luego Connectors), pulsa Add y después Add custom connector, pega la dirección de arriba, pulsa Continue y luego Add. Después inicia sesión como en el paso 2."
        ),
        "claude_steps": [
            "Abre {link} (es un conector Community) y pulsa Connect to Claude o Add, según lo que muestre la página.",
            "Inicia sesión en Genos cuando te lo pida, revisa lo que solicita la app y aprueba.",
        ],
        "h_code": "Claude Code",
        "code_run": "Ejecuta esto en una terminal:",
        "code_signin": "Después abre /mcp dentro de Claude Code e inicia sesión en genos.",
        "plan": "Conectar una app de IA requiere Genos Core o superior.",
        "revoke": (
            "Para terminar el acceso de una app, abre {menu} y revócala. "
            "Deja de funcionar en su siguiente solicitud."
        ),
        "menu": "Ajustes > Desarrolladores > Apps conectadas",
    },
    "fr": {
        "title": "Commencer ici",
        "intro": (
            "Genos réunit le chat, les tâches et les notes de votre équipe dans un seul espace, "
            "pour que le travail et la conversation qui l'entoure restent liés."
        ),
        "bullets": [
            "Chat : discutez avec votre équipe et transformez un fil en tâche.",
            "Tâches : projets, jalons et tableaux. Chaque tâche a ses propres notes et sa discussion.",
            "Notes : des notes privées pour vous et des dossiers partagés avec votre équipe.",
            "Spotlight : l'assistant IA. Appuyez sur Cmd-K (Ctrl-K sous Windows) et posez vos "
            "questions sur tout ce que vous pouvez voir.",
            "Une entreprise avec plusieurs départements : une fois votre équipe créée, ouvrez « Organising a large workspace: one team, many departments » dans le dossier Genos Guide.",
        ],
        "graph": (
            "Graphique des tâches : ouvrez-le sur un jalon pour voir quand le travail sera fini, qui porte quoi et quoi commencer maintenant."
        ),
        "graph_link": "En images : {link}",
        "graph_label": "Le graphique des tâches",
        "h_connect": "Connectez votre app d'IA",
        "connect_intro": (
            "Vous pouvez laisser une app d'IA comme Claude travailler dans Genos en votre nom. "
            "En approuvant la connexion, vous voyez ce qu'elle demande ; la suppression reste "
            "désactivée sauf si vous la cochez."
        ),
        "quick_start": "Toutes les étapes, avec images : {link}",
        "quick_start_label": "Démarrage rapide : Genos avec Claude",
        "url_label": "Votre adresse Genos pour les apps d'IA :",
        "url_hint": "Saisissez-la exactement ainsi : sans barre oblique à la fin et rien après.",
        "url_missing": (
            "(demandez l'adresse de l'API à votre administrateur Genos ; elle se termine par {path})"
        ),
        "h_claude": "claude.ai et Claude Desktop",
        "claude_directory_label": "Genos dans l'annuaire de Claude",
        "claude_fallback": (
            "Vous ne trouvez pas Genos, ou votre organisation limite l'annuaire ? Ajoutez-le par son adresse : ouvrez Plugins (ou Customize puis Connectors), appuyez sur Add, puis Add custom connector, collez l'adresse ci-dessus, appuyez sur Continue puis sur Add. Connectez-vous ensuite comme à l'étape 2."
        ),
        "claude_steps": [
            "Ouvrez {link} (c'est un connecteur Community) et appuyez sur Connect to Claude ou sur Add, selon ce que la page affiche.",
            "Connectez-vous à Genos quand on vous le demande, vérifiez ce que l'app demande, puis "
            "approuvez.",
        ],
        "h_code": "Claude Code",
        "code_run": "Exécutez ceci dans un terminal :",
        "code_signin": "Ouvrez ensuite /mcp dans Claude Code et connectez-vous à genos.",
        "plan": "Connecter une app d'IA nécessite Genos Core ou supérieur.",
        "revoke": (
            "Pour mettre fin à l'accès d'une app, ouvrez {menu} et révoquez-la. "
            "Elle cesse de fonctionner dès sa requête suivante."
        ),
        "menu": "Paramètres > Développeur > Apps connectées",
    },
    "hi": {
        "title": "यहाँ से शुरू करें",
        "intro": (
            "Genos आपकी टीम की चैट, टास्क और नोट्स को एक ही वर्कस्पेस में रखता है, "
            "ताकि काम और उस पर होने वाली बातचीत जुड़ी रहे।"
        ),
        "bullets": [
            "चैट: टीम से बात करें और किसी थ्रेड को टास्क में बदलें।",
            "टास्क: प्रोजेक्ट, माइलस्टोन और बोर्ड। हर टास्क के अपने नोट्स और चर्चा होती है।",
            "नोट्स: आपके निजी नोट्स और टीम के साथ साझा फ़ोल्डर।",
            "Spotlight: AI असिस्टेंट। Cmd-K (Windows पर Ctrl-K) दबाएँ और जो कुछ आप देख सकते हैं, "
            "उसके बारे में पूछें।",
            "कई विभागों वाली कंपनी: टीम बनने के बाद Genos Guide फ़ोल्डर में “Organising a large workspace: one team, many departments” खोलें।",
        ],
        "graph": (
            "कार्य ग्राफ़: इसे किसी माइलस्टोन पर खोलें और देखें कि काम कब पूरा होगा, किसके पास क्या है और अभी क्या शुरू करना है।"
        ),
        "graph_link": "चित्रों के साथ: {link}",
        "graph_label": "कार्य ग्राफ़",
        "h_connect": "अपना AI ऐप कनेक्ट करें",
        "connect_intro": (
            "आप Claude जैसे AI ऐप को अपनी ओर से Genos में काम करने दे सकते हैं। कनेक्शन मंज़ूर "
            "करते समय आपको दिखता है कि वह क्या माँगता है; डिलीट करना बंद रहता है जब तक आप उसे "
            "चुन न लें।"
        ),
        "quick_start": "चित्रों के साथ हर चरण: {link}",
        "quick_start_label": "क्विक स्टार्ट: Claude के साथ Genos",
        "url_label": "AI ऐप्स के लिए आपका Genos पता:",
        "url_hint": "इसे ठीक वैसे ही लिखें: अंत में स्लैश नहीं और उसके बाद कुछ नहीं।",
        "url_missing": "(API का पता अपने Genos एडमिन से पूछें; वह {path} पर खत्म होता है)",
        "h_claude": "claude.ai और Claude Desktop",
        "claude_directory_label": "Claude डायरेक्टरी में Genos",
        "claude_fallback": (
            "Genos नहीं मिल रहा, या आपका संगठन डायरेक्टरी सीमित करता है? तो पते से जोड़ें: Plugins खोलें (या Customize, फिर Connectors), Add दबाएँ, फिर Add custom connector चुनें, ऊपर दिया गया पता चिपकाएँ, Continue और फिर Add दबाएँ। फिर चरण 2 की तरह साइन इन करें।"
        ),
        "claude_steps": [
            "{link} खोलें (यह एक Community कनेक्टर है) और पेज पर जो दिखे, वह Connect to Claude या Add दबाएँ।",
            "पूछे जाने पर Genos में साइन इन करें, देखें कि ऐप क्या माँग रहा है, फिर मंज़ूर करें।",
        ],
        "h_code": "Claude Code",
        "code_run": "टर्मिनल में यह चलाएँ:",
        "code_signin": "फिर Claude Code में /mcp खोलें और genos में साइन इन करें।",
        "plan": "AI ऐप कनेक्ट करने के लिए Genos Core या उससे ऊपर का प्लान चाहिए।",
        "revoke": (
            "किसी ऐप की पहुँच खत्म करने के लिए {menu} खोलें और उसे रद्द करें। "
            "वह अपने अगले अनुरोध से काम करना बंद कर देता है।"
        ),
        "menu": "सेटिंग्स > डेवलपर > कनेक्टेड ऐप",
    },
    "zh": {
        "title": "从这里开始",
        "intro": "Genos 把团队的聊天、任务和笔记放在同一个工作区里，让工作和围绕它的讨论始终相连。",
        "bullets": [
            "聊天：与团队交流，并可把一个话题串直接转成任务。",
            "任务：项目、里程碑和看板。每个任务都有自己的笔记和讨论。",
            "笔记：只属于你的私人笔记，以及与团队共享的文件夹。",
            "Spotlight：AI 助手。按 Cmd-K（Windows 为 Ctrl-K），即可询问你能看到的任何内容。",
            "有多个部门的公司：创建团队后，请在 Genos Guide 文件夹中打开《Organising a large workspace: one team, many departments》。",
        ],
        "graph": ("任务图：在里程碑上打开它，查看工作何时完成、谁负责什么，以及现在该开始什么。"),
        "graph_link": "图文说明：{link}",
        "graph_label": "任务图",
        "h_connect": "连接你的 AI 应用",
        "connect_intro": (
            "你可以让 Claude 等 AI 应用以你的身份在 Genos 中工作。批准连接时会显示它请求的权限；"
            "除非你勾选，否则删除权限保持关闭。"
        ),
        "quick_start": "图文步骤：{link}",
        "quick_start_label": "快速入门：用 Claude 使用 Genos",
        "url_label": "供 AI 应用使用的 Genos 地址：",
        "url_hint": "请按原样输入：末尾不要加斜杠，后面也不要加任何内容。",
        "url_missing": "（请向 Genos 管理员询问 API 地址，它以 {path} 结尾）",
        "h_claude": "claude.ai 和 Claude Desktop",
        "claude_directory_label": "Claude 目录中的 Genos",
        "claude_fallback": (
            "找不到 Genos，或你的组织限制了目录？请改用地址添加：打开 Plugins（或 Customize 中的 Connectors），点击 Add，再点击 Add custom connector，粘贴上面的地址，依次点击 Continue 和 Add。然后按第 2 步登录。"
        ),
        "claude_steps": [
            "打开 {link}（它是 Community 连接器），然后点击页面上显示的 Connect to Claude 或 Add。",
            "按提示登录 Genos，查看应用请求的内容，然后批准。",
        ],
        "h_code": "Claude Code",
        "code_run": "在终端中运行：",
        "code_signin": "然后在 Claude Code 中打开 /mcp，登录 genos。",
        "plan": "连接 AI 应用需要 Genos Core 或更高版本。",
        "revoke": "要结束某个应用的访问权限，请打开 {menu} 并撤销它。它在下一次请求时就会失效。",
        "menu": "设置 > 开发者 > 已连接的应用",
    },
    "ar": {
        "title": "ابدأ من هنا",
        "intro": (
            "يجمع Genos الدردشة والمهام والملاحظات الخاصة بفريقك في مساحة عمل واحدة، "
            "فيبقى العمل والحديث عنه مترابطين."
        ),
        "bullets": [
            "الدردشة: تحدّث مع فريقك وحوّل أي محادثة إلى مهمة.",
            "المهام: مشاريع ومراحل ولوحات. لكل مهمة ملاحظاتها ونقاشها.",
            "الملاحظات: ملاحظات خاصة بك ومجلدات تشاركها مع فريقك.",
            "Spotlight: مساعد الذكاء الاصطناعي. اضغط Cmd-K (أو Ctrl-K على Windows) واسأل عن "
            "أي شيء يمكنك رؤيته.",
            "شركة بها أقسام كثيرة: بعد إنشاء فريقك، افتح «Organising a large workspace: one team, many departments» في مجلد Genos Guide.",
        ],
        "graph": (
            "الرسم البياني للمهمة: افتحه من أي مرحلة لترى متى ينتهي العمل، ومن يتولى ماذا، وما الذي تبدأ به الآن."
        ),
        "graph_link": "بالصور: {link}",
        "graph_label": "الرسم البياني للمهمة",
        "h_connect": "اربط تطبيق الذكاء الاصطناعي",
        "connect_intro": (
            "يمكنك السماح لتطبيق ذكاء اصطناعي مثل Claude بالعمل في Genos نيابةً عنك. عند الموافقة "
            "على الربط ترى ما يطلبه التطبيق، ويبقى الحذف معطّلاً ما لم تحدده."
        ),
        "quick_start": "كل خطوة بالصور: {link}",
        "quick_start_label": "البدء السريع: Genos مع Claude",
        "url_label": "عنوان Genos لتطبيقات الذكاء الاصطناعي:",
        "url_hint": "اكتبه تمامًا كما هو: بلا شرطة مائلة في النهاية ولا شيء بعده.",
        "url_missing": "(اطلب عنوان واجهة API من مسؤول Genos؛ وينتهي بـ {path})",
        "h_claude": "claude.ai وClaude Desktop",
        "claude_directory_label": "Genos في دليل Claude",
        "claude_fallback": (
            "لا تجد Genos، أو تقيّد مؤسستك الدليل؟ أضِفه بالعنوان بدلًا من ذلك: افتح Plugins (أو Customize ثم Connectors)، اضغط Add ثم Add custom connector، والصق العنوان أعلاه، ثم اضغط Continue ثم Add. بعد ذلك سجّل الدخول كما في الخطوة 2."
        ),
        "claude_steps": [
            "افتح {link} (وهو موصّل Community) ثم اضغط Connect to Claude أو Add، حسب ما تعرضه الصفحة.",
            "سجّل الدخول إلى Genos عند الطلب، وراجع ما يطلبه التطبيق، ثم وافق.",
        ],
        "h_code": "Claude Code",
        "code_run": "شغّل هذا الأمر في الطرفية:",
        "code_signin": "ثم افتح /mcp داخل Claude Code وسجّل الدخول إلى genos.",
        "plan": "ربط تطبيق ذكاء اصطناعي يتطلب Genos Core أو أعلى.",
        "revoke": ("لإنهاء وصول تطبيق، افتح {menu} وألغِ وصوله. يتوقف عن العمل عند طلبه التالي."),
        "menu": "الإعدادات > المطور > التطبيقات المتصلة",
    },
}

LOCALES = tuple(_COPY)

# The marker: a note the person owns whose title is one of these. (No column or
# migration; the title is what `create_for` and `adopt_for_team` look for.)
TITLES = frozenset(copy["title"] for copy in _COPY.values())


def resolve_locale(user=None, request=None) -> str:
    """The locale to write the note in: the account's own `language` when it is
    set, else the browser's `Accept-Language` (the first tag with a copy here),
    else English. Never raises."""
    try:
        language = (getattr(user, "language", None) or "").strip().lower().split("-")[0]
        if language in _COPY:
            return language
        header = (request.META.get("HTTP_ACCEPT_LANGUAGE") or "") if request is not None else ""
        for chunk in header.split(","):
            primary = chunk.split(";")[0].strip().lower().split("-")[0]
            if primary in _COPY:
                return primary
    except Exception:  # noqa: BLE001 - a malformed header costs the language, nothing else
        pass
    return DEFAULT_LOCALE


def mcp_url() -> str:
    """The address a person pastes into an AI app, or "" when it is not known.

    `mcp_oauth.resource_identifier()` is the one definition (the OAuth metadata and the
    token audience use it): the API origin from `API_PUBLIC_BASE_URL` plus the MCP path, no
    trailing slash, no query string. It is only a usable address with an origin in front.
    """
    if not mcp_oauth.public_base():
        return ""
    return mcp_oauth.resource_identifier()


def docs_url(page: str) -> str:
    """A public docs page, or "" when the app's own address is not known."""
    base = (getattr(settings, "FRONTEND_BASE_URL", "") or "").rstrip("/")
    return f"{base}/docs/{page}" if base else ""


def quick_start_url() -> str:
    """The public quick start page (MIP-2692), or "" when the app's own address is not known."""
    return docs_url("quick-start")


def claude_steps_plain(locale: str) -> list[str]:
    """The claude.ai steps as plain text, for a note that cannot carry a link: the directory link
    reads "label (address)" (MIP-3261). `_markdown` writes the same step with a real link."""
    copy = _COPY[locale]
    plain = f"{copy['claude_directory_label']} ({CLAUDE_DIRECTORY_URL})"
    return [step.format(link=plain) for step in copy["claude_steps"]]


def _markdown(locale: str) -> str:
    copy = _COPY[locale]
    lines = [copy["intro"], ""]
    # The task graph follows the Tasks bullet (the second one), with its picture guide (MIP-3207).
    graph = copy["graph"]
    graph_url = docs_url("task-graph")
    if graph_url:
        graph += " " + copy["graph_link"].format(link=f"[{copy['graph_label']}]({graph_url})")
    bullets = [*copy["bullets"][:2], graph, *copy["bullets"][2:]]
    lines += [f"- {bullet}" for bullet in bullets]

    url = mcp_url()
    lines += ["", f"## {copy['h_connect']}", "", copy["connect_intro"], ""]
    guide = quick_start_url()
    if guide:
        link = f"[{copy['quick_start_label']}]({guide})"
        lines += [copy["quick_start"].format(link=link), ""]
    if url:
        lines += [copy["url_label"], "", f"`{url}`", "", copy["url_hint"], ""]
    lines += [f"### {copy['h_claude']}", ""]
    directory = f"[{copy['claude_directory_label']}]({CLAUDE_DIRECTORY_URL})"
    steps = [step.format(link=directory) for step in copy["claude_steps"]]
    lines += [f"{i}. {step}" for i, step in enumerate(steps, start=1)]
    # The fallback (the custom connector address) only reads when the address is shown above it.
    if url:
        lines += ["", copy["claude_fallback"]]
    if url:
        lines += ["", f"### {copy['h_code']}", "", copy["code_run"], ""]
        lines += ["```", f"claude mcp add --transport http genos {url}", "```", ""]
        lines += [copy["code_signin"]]
    lines += ["", copy["plan"], "", copy["revoke"].format(menu=copy["menu"])]
    return "\n".join(lines)


def build(locale: str) -> tuple[str, list]:
    """`(title, BlockNote blocks)` in that locale (English when it is unknown)."""
    if locale not in _COPY:
        locale = DEFAULT_LOCALE
    return _COPY[locale]["title"], markdown_to_blocks(_markdown(locale))


def _eligible(user) -> bool:
    if user is None or getattr(user, "pk", None) is None:
        return False
    if getattr(user, "is_demo", False) or getattr(user, "is_system_user", False):
        return False
    # A reviewer account owns a seeded demo team and builds its own sample data.
    from origin.management.commands.create_reviewer_account import reviewer_team

    return reviewer_team(user) is None


def _create(user, locale: str) -> PersonalNoteMaster | None:
    with transaction.atomic():
        # Serialise on the account: a concurrent call waits here, then sees the note.
        locked = CustomUser.objects.select_for_update().filter(pk=user.pk).first()
        if locked is None:
            return None
        if PersonalNoteMaster.objects.filter(owner=locked, title__in=TITLES).exists():
            return None
        title, body = build(locale)
        note = PersonalNoteMaster.objects.create(team=None, owner=locked, title=title, body=body)
        NotePermissionMaster.objects.create(
            team=None,
            user=locked,
            note_id=note.note_id,
            note_type=NOTE_TYPE_PERSONAL,
            role_id=ROLE_OWNER,
        )
        snapshot_note_version(
            team=None,
            editor=locked,
            note_type=NOTE_TYPE_PERSONAL,
            note_id=note.note_id,
            title=note.title,
            body=note.body,
        )
        return note


def create_for(user, *, request=None, language: str | None = None):
    """Give a NEW account its one "Start here" note. Returns the note, or None when
    nothing was created (already has one, not eligible, or a failure).

    Never raises: the caller is a signup, and the account is created regardless."""
    try:
        if not _eligible(user):
            return None
        locale = language if language in _COPY else resolve_locale(user, request)
        return _create(user, locale)
    except Exception as exc:  # noqa: BLE001 - the signup must not depend on this note
        # The type only: an exception's text can quote the address (MIP-622).
        logger.error(
            "start-here note failed user=%s: %s", getattr(user, "pk", None), describe_exception(exc)
        )
        return None


def adopt_for_team(user, team) -> bool:
    """Give the person's team-less "Start here" note to the first team they join.

    Called from `guide_notes.seed_guide_notes`. Notes are listed per team, so until
    this runs the note is not shown anywhere. A no-op when there is nothing to
    adopt (existing accounts, or already adopted). Never raises. Returns whether a
    note was moved.
    """
    try:
        with transaction.atomic():
            notes = list(
                PersonalNoteMaster.objects.select_for_update().filter(
                    owner=user, team__isnull=True, title__in=TITLES
                )
            )
            for note in notes:
                # Instances, not `QuerySet.update`: saving is what tells the browser's
                # change feed that the team's My Notes list moved.
                note.team = team
                note.save(update_fields=["team", "ts_updated_at"])
                for grant in NotePermissionMaster.objects.filter(
                    user=user, note_type=NOTE_TYPE_PERSONAL, note_id=note.note_id
                ):
                    grant.team = team
                    grant.save(update_fields=["team", "ts_updated_at"])
                NoteVersionMaster.objects.filter(
                    note_type=NOTE_TYPE_PERSONAL, note_id=note.note_id
                ).update(team=team)
            return bool(notes)
    except Exception as exc:  # noqa: BLE001 - joining a team matters more than this note
        logger.error(
            "start-here note adoption failed user=%s: %s",
            getattr(user, "pk", None),
            describe_exception(exc),
        )
        return False
