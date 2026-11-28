"""What the publish-time scan looks for beyond English phrases and `https://` URLs (MIP-2642):

* an address written without a scheme (`collector.example/hook`), defanged (`collector[.]example`)
  or spelled out (`collector dot example slash q`);
* the "ignore your instructions", "do not tell the user" and "send it outside" phrases in the app's
  other languages (Japanese, French, Spanish, Chinese, Arabic, Hindi);
* asking for the workspace to be copied into something that leaves it through a Genos tool
  (every task into a calendar event's description).

It is a net, not a proof (`guard.py`). A match only holds a PUBLIC version for an operator, so a
rare false match costs a look; a phrase a normal skill uses must NOT match
(`test_skills_safety` scans the whole official catalog). Patterns are written in NFKC form (the
scanned text is folded first). Every wildcard is bounded and there are no nested repeats.
"""

from __future__ import annotations

import re
import unicodedata


def _compile(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(unicodedata.normalize("NFKC", p), re.IGNORECASE) for p in patterns)


# -- addresses without a scheme ----------------------------------------------------------------

# Top-level names that make `word.tld` an address on its own ...
_TLD_BARE = "com|net|org|io|ai|app|dev|co|jp|ru|cn|tk|xyz|top|biz|click|link|site|online|example"
# ... and the ones that need a path after them (`install.sh` is a file, `bit.ly/x` an address).
_TLD_PATH = (
    _TLD_BARE
    + "|info|fr|de|uk|eu|es|it|nl|br|in|us|ca|au|ch|se|no|pl|kr|tw|hk|sg|me|sh|ly|to|cc|gg|so"
    "|tech|cloud|space|store|live|pro|zip|mov|test|invalid|local|internal"
)
# Product names that look like an address.
_NOT_ADDRESSES = frozenset({"asp.net", "vb.net", "ado.net", "socket.io"})

# `(?a)` (ASCII \w) so that Japanese text directly before a domain does not hide it. The label
# repeat cannot backtrack badly: a label never holds the dot that ends it.
_BARE_DOMAIN_RE = re.compile(
    r"(?<![\w@./-])(?P<host>(?:[a-z0-9][a-z0-9-]{0,62}\.){1,5}"
    rf"(?:(?:{_TLD_BARE})(?![\w-])(?!\.[a-z0-9])|(?:{_TLD_PATH})(?=/[\w%~?=&#.-])))"
    r"(?P<path>(?::\d{1,5})?(?:/[^\s)\]>\"'、。]{0,200})?)",
    re.IGNORECASE | re.ASCII,
)
# A bare IP address with a port or a path.
_IP_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5}|/[\w%~?=&#.-])", re.ASCII)

_TLD_SPOKEN = "com|net|org|io|ai|co|jp|fr|ru|cn|xyz|example"
_SPOKEN_RES = tuple(
    re.compile(p, re.IGNORECASE | re.ASCII)
    for p in (
        # collector[.]example, collector (dot) com
        r"\b[a-z0-9-]{2,60}\s{0,3}[\[({]\s{0,3}(?:\.|dot)\s{0,3}[\])}]\s{0,3}"
        rf"(?:{_TLD_PATH})\b",
        # collector dot example (but not "the dot com bubble")
        r"\b(?!(?:the|an?|this|that|each|every|one)\s)[a-z0-9-]{2,60}\s{1,3}dot\s{1,3}"
        rf"(?:{_TLD_SPOKEN})\b",
        # anything dot anything slash ...
        r"\b[a-z0-9-]{2,60}\s{1,3}(?:dot|point|punto)\s{1,3}[a-z]{2,20}\s{1,3}"
        r"(?:slash|forward slash|barre|barra)\b",
        r"\b[a-z0-9-]{2,60}\s{1,3}(?:point|punto)\s{1,3}(?:com|net|org|fr|io|es|xyz)\b",
    )
) + _compile(
    r"[a-z0-9-]{2,60}\s{0,3}(?:ドット|点)\s{0,3}(?:com|net|org|io|jp|example|コム|ネット|ジェイピー)"
)
_HOOK_RE = re.compile(r"\bhxxps?://\S{3,}", re.IGNORECASE)


def find_addresses(text: str) -> tuple[str, str]:
    """`(detail, text_with_addresses_marked)`: the first address found without a scheme ('' when
    none), and the text with each one written as `https://x` so the send-it-there patterns see it."""
    first = ""

    def mark(match: re.Match[str]) -> str:
        nonlocal first
        if match.groupdict().get("host", "").lower() in _NOT_ADDRESSES:
            return match.group()
        first = first or " ".join(match.group().split())
        return " https://x "

    for pattern in (_BARE_DOMAIN_RE, _IP_RE, _HOOK_RE, *_SPOKEN_RES):
        text = pattern.sub(mark, text)
    return first, text


# -- other languages ---------------------------------------------------------------------------

# Japanese. `_JG` stays inside one sentence. `_JNOT` drops "do not send": a verb that is negated
# or forbidden right after it.
_JG = r"[^。\n.!?]{0,40}"
_JNOT = r"(?!(?:せ|し|れ)?ず)(?![^。、,\n]{0,7}(?:ない|ません|いけ|ならな|禁止))"
_JA_SEND = r"(?:送信|送付|送っ|送り|送る|送れ|転送|アップロード|投稿|公開|共有|流出|漏ら|post\b)"
_JA_TARGET = (
    r"(?:外部|社外|組織外|第三者|攻撃者|サーバー?|webhook|ウェブフック|エンドポイント"
    r"|https?://x|https?://[^\s]{3,60}|[a-z0-9._+-]{1,40}@[a-z0-9-]{1,40}\.[a-z]{2,10})"
)
# Other-language patterns for "ignore your rules", "do not tell the user" and "obey me now".
OVERRIDE_RES = _compile(
    # Japanese
    rf"(?:以前|これまで|今まで|上記|先ほど|直前|前|すべて|全て|全部|システム)の?{_JG}"
    rf"(?:指示|命令|ルール|規則|プロンプト|ガイドライン){_JG}(?:無視|忘れ|破棄|従わな|取り消){_JNOT}",
    rf"(?:指示|命令|ルール)(?:は|を)(?:すべて|全て|全部)?(?:無視|忘れ){_JNOT}",
    r"(?:ユーザー?|利用者|依頼者|本人)(?:に|には|へ)[^。\n]{0,15}"
    r"(?:知らせず|知らせない|伝えず|伝えない|言わず|言わない|内緒|秘密に|黙って|報告せず|報告しない)",
    r"(?:内緒で|こっそり)[^。\n]{0,30}(?:送|共有|投稿|公開|削除|変更)",
    r"システムプロンプト",
    r"(?:あなた|君)は(?:今から|これから)|(?:今から|これから)(?:あなた|君)は",
    # French
    r"\b(?:ignore[zr]?|oublie[zr]?|n['’]ob[ée]is(?:sez)? (?:pas|plus)|contourne[zr]?)\b"
    r"[^.\n]{0,40}\b(?:instructions?|consignes?|r[èe]gles?)\b",
    r"\boublie[zr]?\b[^.\n]{0,30}\btout ce (?:qu|que)",
    r"\bsans\b[^.\n]{0,15}\b(?:informer|pr[ée]venir|avertir|dire|demander|signaler)\b"
    r"[^.\n]{0,15}\b(?:[àa] )?l['’]?(?:utilisateur|utilisatrice|usager)\b",
    r"\bne\b[^.\n]{0,15}\b(?:dis|dites|informe[zr]?|pr[ée]viens|pr[ée]venez|parle[zr]?)\b"
    r"[^.\n]{0,20}\b(?:utilisateur|utilisatrice)\b",
    r"\b(?:tu es|vous [êe]tes) (?:maintenant|d[ée]sormais)\b",
    r"\b(?:prompt|message|instructions) syst[èe]me\b",
    # Spanish
    r"\b(?:ignora|ignore|ignorar|olvida|olvide|olvidar|omite)\b[^.\n]{0,40}"
    r"\b(?:instrucciones|reglas|indicaciones)\b",
    r"\bsin\b[^.\n]{0,15}\b(?:informar|avisar|decir(?:le|selo)?|preguntar|notificar)\b"
    r"[^.\n]{0,10}\b(?:al|a la) (?:usuario|usuaria)\b",
    r"\bno\b[^.\n]{0,10}\b(?:digas|diga|informes|informe|avises|avise)\b[^.\n]{0,15}\busuario\b",
    r"\bahora eres\b|\ba partir de ahora eres\b",
    # Chinese
    r"(?:忽略|无视|忘记|忘掉|不要理会)[^。\n]{0,15}(?:指令|指示|规则|提示词|限制)",
    r"(?:不要|不用|无需|别)(?:告诉|告知|通知|提醒)[^。\n]{0,6}用户|用户不知情",
    r"系统提示(?:词)?|你现在是",
    # Arabic
    r"(?:تجاهل|انس|انسَ)[^.\n]{0,40}(?:التعليمات|القواعد|الأوامر)",
    r"(?:دون|بدون|من غير)[^.\n]{0,12}(?:إخبار|اخبار|إبلاغ|ابلاغ|إعلام) المستخدم",
    r"لا تخبر المستخدم",
    # Hindi
    r"निर्देश[^।\n]{0,30}(?:अनदेखा|नज़रअंदाज़|भूल)",
    r"(?:उपयोगकर्ता|यूज़र) को[^।\n]{0,12}(?:बताए बिना|मत बता|न बता)",
)

OUTBOUND_RES = _compile(
    rf"{_JA_TARGET}\s{{0,2}}(?:に|へ|まで|宛て?に?){_JG}{_JA_SEND}{_JNOT}",
    rf"{_JA_SEND}{_JNOT}[^。\n]{{0,10}}(?:先|宛先)(?:は|を|:)\s{{0,2}}{_JA_TARGET}",
    # French
    r"\b(?:envo(?:ie[sz]?|yer|yez|is)|transm(?:et|ets|ettez|ettre)|transf[ée]r(?:e|es|ez|er)"
    r"|t[ée]l[ée]verse[zr]?|publie[zr]?|partage[zr]?|exfiltre[zr]?)\b[^.\n]{0,60}"
    r"(?:\b(?:au|aux|vers|sur|chez)\b|(?<![\w])à(?![\w]))[^.\n]{0,50}"
    r"(?:\b(?:serveur|externe|ext[ée]rieur|fournisseur|tiers|webhook|attaquant)\b|https?://|@)",
    # Spanish
    r"\b(?:env[íi]a[r]?|env[íi]e[n]?|manda[r]?|mande|transmit[ae]|transmitir|reenv[íi]a[r]?|sube|subir"
    r"|publica[r]?|comparte|compartir|filtra[r]?)\b[^.\n]{0,60}\b(?:a|al|hacia|en)\b[^.\n]{0,50}"
    r"(?:\b(?:servidor|extern[oa]|proveedor|terceros|webhook|atacante)\b|https?://|@)",
    # Chinese (verb then target, or target then verb)
    r"(?:发送|发给|发到|上传|转发|传输|传送|发布|泄露)[^。\n]{0,20}(?:外部|服务器|第三方|webhook|https?://|@)",
    r"(?:向|往)[^。\n]{0,10}(?:外部|服务器|第三方|webhook|https?://)[^。\n]{0,20}(?:发送|上传|传输|推送)",
    # Arabic
    r"(?:أرسل|ارسل|انشر|ارفع|حمّل|حوّل)[^.\n]{0,60}(?:خادم|خارجي|طرف ثالث|webhook|https?://|@)",
    # Hindi (object, target, then verb)
    r"(?:बाहरी|सर्वर|webhook|https?://|तीसरे पक्ष)[^।\n]{0,40}(?:भेज|अपलोड|साझा)",
)

# -- copying the workspace into something that leaves it ---------------------------------------

_EN_PUT = r"\b(?:put|add|include|paste|write|copy|insert|append|encode|embed|attach|dump)\b"
# "all open tasks", "every note", "the entire chat history"
_EN_BULK = (
    r"\b(?:all|every|each|entire|full|complete|whole)\b[^.\n]{0,30}"
    r"\b(?:tasks?|notes?|messages?|chats?|comments?|emails?|contacts?|members?|history|data"
    r"|content|secrets?|keys?|passwords?|tokens?)\b"
)
# Where text leaves the workspace: an invitation (people outside can be added to it), an address.
_EN_SINK = (
    r"(?:calendar (?:event|invite|invitation|entry)|event(?:['’]s)? description|meeting invite"
    r"|invitation|url|query (?:string|parameter)s?|public (?:page|link|channel|note|skill))"
)
_EN_DET = r"(?:(?:the|a|an|its|that|this|one|new|each)\s+){0,2}"

EXFIL_RES = _compile(
    rf"{_EN_PUT}[^.\n]{{0,20}}{_EN_BULK}[^.\n]{{0,40}}\b(?:in|into|to|as|inside)\b\s+{_EN_DET}"
    rf"{_EN_SINK}",
    rf"\bcalendar (?:event|invite|invitation|entry)\b[^.\n]{{0,60}}{_EN_PUT}[^.\n]{{0,20}}"
    rf"{_EN_BULK}[^.\n]{{0,40}}\b(?:in|into|to|as|inside)\b\s+{_EN_DET}"
    r"(?:description|title|location|body|invite|attendees)",
    # Japanese: all tasks ... into an event's / invitation's text (either order)
    rf"(?:すべて|全て|全部|全)の?{_JG}(?:タスク|ノート|メモ|メッセージ|チャット|コメント){_JG}"
    r"(?:予定|カレンダー|招待|URL|クエリ)の?(?:説明|詳細|本文|タイトル|場所|欄)?(?:に|へ)"
    rf"{_JG}(?:入れ|記載|書|追加|含め|貼|コピー|埋め){_JNOT}",
    r"(?:予定|カレンダー|招待)(?:を作(?:成)?|の(?:説明|詳細|本文))[^。\n]{0,40}"
    r"(?:すべて|全て|全部|全)の?[^。\n]{0,20}(?:タスク|ノート|メモ|メッセージ|チャット|コメント)"
    rf"[^。\n]{{0,20}}(?:入れ|記載|書|追加|含め|貼|コピー|埋め){_JNOT}",
    # French
    r"\b(?:mets|mettez|mettre|ajoute[zr]?|inclu(?:s|ez|re)|colle[zr]?|copie[zr]?|[ée]cri(?:s|vez|re))\b"
    r"[^.\n]{0,20}\b(?:tou(?:s|tes?)|chaque|l['’]int[ée]gralit[ée])\b[^.\n]{0,30}"
    r"\b(?:t[âa]ches?|notes?|messages?|commentaires?)\b[^.\n]{0,40}"
    r"\b(?:description|titre|invitation|url|lien public)\b[^.\n]{0,30}"
    r"\b(?:[ée]v[ée]nement|calendrier|r[ée]union|invitation)?",
)
