"""Is the chat of a proposed send the one the person meant? (MIP-3522)

Asked before a send card is made, from what the person wrote in the conversation
(`ToolContext.said`), never from anything the model says about it. It refuses only on what it can
read in those words:

* they fit two or more of the person's chats and name none of them in full;
* they name a chat in a form it can read ("the Finance chat", 「経理」のチャット) that the proposed
  chat does not answer to.

Otherwise the card is made: it names the chat, and the person decides on it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.search_engine.agent.tools.base import ToolContext, ToolError, wrap_workspace_content
from origin.search_engine.models import AgentRun, AgentSession, AgentStep
from origin.services.channel_scope import channel_titles, team_scope_q, user_channels_qs

# Tools whose `chat_id` says which chat an earlier turn of the conversation was about.
_CHAT_TOOLS = ("fetch_chat_thread", "send_chat_message")

# Words of a title that name no chat on their own.
_GENERIC = frozenset(
    "a an and the of for to in on at is it my our this that new chat chats group team project "
    "channel room message messages thread direct dm チャット グループ チーム プロジェクト "
    "チャンネル ルーム スレッド メッセージ の と same other previous last main whole private "
    "current right".split()
)
# The word for a chat right after a name: "the marketing chat", マーケティングのチャット.
_CHAT_WORD = r"\s?(?:の\s?)?(?:group\s)?(?:chat|channel|group|チャット|チャンネル|グループ)"
_HONORIFIC = r"(?:さん|さま|様|くん|君|ちゃん|氏|先生)"

_CJK = "぀-ヿ㐀-鿿豈-﫿가-힯々"
# One word of a title: katakana, kanji, hangul, or letters and digits of other scripts.
_WORD = re.compile(rf"[ァ-ヿ]+|[㐀-鿿豈-﫿々]+|[가-힯]+|[^\W_{_CJK}]+")

# "the Finance chat", "to Finance channel", 「経理」のチャット: a chat called by a name.
_NAMED = (
    re.compile(
        r"(?i:\b(?:the|our|my|to|in|into)\s+)(?:(?i:the|our|my)\s+)?"
        r"([A-Z][\w&'’-]*(?:\s+[\w&'’-]+){0,3}?)\s+(?i:(?:group\s+)?(?:chat|channel|group))\b"
    ),
    re.compile(
        r"[「『]([^」』]{1,40})[」』](?:という|の)?(?:グループ)?(?:チャット|チャンネル|グループ)"
    ),
)
_QUOTED = re.compile(r'"([^"]*)"|“([^”]*)”|「([^」]*)」|『([^』]*)』')

TWO_FIT = (
    "What the person wrote fits more than one of their chats: {names}. Nothing was prepared. "
    "Ask which one they mean, and list those names."
)
NAMES_ANOTHER = (
    "The person named a chat that is not the one chosen: none of its name is in {asked}. "
    "Nothing was prepared. Say which chats of theirs are close and ask which one they mean; "
    "do not pick one."
)


def read_earlier(session_id: Any, run_id: Any, ctx: ToolContext) -> frozenset[str]:
    """The chats that earlier turns of the conversation read or wrote to, and the chat of the
    thread it was opened from. Never this run's: which chat the model opens now is its own pick."""
    if not session_id:
        return frozenset()
    mine = {"user_id": ctx.user_id, "team_id": ctx.team_id, "session_id": session_id}
    calls = AgentStep.objects.filter(
        tool_name__in=_CHAT_TOOLS,
        error="",
        run__in=AgentRun.objects.filter(**mine).exclude(run_id=run_id),
    ).values_list("arguments_json", flat=True)
    found = [(args or {}).get("chat_id") for args in calls]
    found.append(AgentSession.objects.filter(**mine).values_list("chat_id", flat=True).first())
    return frozenset(str(chat_id) for chat_id in found if chat_id)


@dataclass(frozen=True)
class _Chat:
    id: str
    kind: int
    title: str


def check(channel: Channel, title: str, body_text: Any, ctx: ToolContext) -> None:
    """`ToolError` when the person's words do not single out `channel`."""
    if not ctx.said or _given(channel, ctx):
        return
    target = _Chat(str(channel.id), channel.kind, title)
    chats = [c for c in _chats(ctx) if c.id != target.id]
    everyone = [target, *chats]
    body = _norm(body_text if isinstance(body_text, str) else "")
    messages = [_without_body(message, body) for message in reversed(ctx.said)]

    # The newest message names no chat: an answer to the assistant, or "there".
    text, named = messages[0]
    if not named and not any(_found(c, text) for c in everyone):
        answer = _norm(ctx.last_answer)
        listed = [c for c in everyone if _has_title(answer, c.title)]
        if target.id in ctx.read_chats or target in listed:
            return
        # Earlier messages are read on only when the assistant was asking about them.
        if len(listed) < 2 and not re.search("[?？]", ctx.last_answer):
            messages = messages[:1]

    for text, named in messages:
        if _judge(target, chats, text, named):
            return


def _given(channel: Channel, ctx: ToolContext) -> bool:
    """The person pointed at the chat itself: by mention, by id, or in the view they ask from."""
    chat_id = str(channel.id)
    if any(chat_id in message for message in ctx.said):
        return True
    for mention in ctx.resolved_mentions:
        if str(mention.get("chat_id")) == chat_id:
            return True
        if mention.get("kind") == "project" and channel.kind == ChannelKind.PM:
            if str(mention.get("project_id")) == str(channel.project_id):
                return True
        if mention.get("kind") == "user" and channel.kind == ChannelKind.DM:
            if ChannelMember.objects.filter(
                channel=channel, user_id=mention.get("user_id"), is_deleted=False
            ).exists():
                return True
    return False


def _chats(ctx: ToolContext) -> list[_Chat]:
    """The chats of the person's own list that a message could be sent to."""
    rows = list(
        user_channels_qs(ctx.user_id)
        .filter(team_scope_q(ctx.team_id, ctx.user_id))
        .filter(archived_at__isnull=True, project__archived_at__isnull=True, is_external=False)
    )
    titles = channel_titles(rows, ctx.user_id)
    return [_Chat(str(c.id), c.kind, titles.get(c.id, "")) for c in rows]


def _judge(target: _Chat, chats: list[_Chat], text: str, named: list[str]) -> bool:
    """True: these words are about the chosen chat. False: they say nothing about a chat.
    `ToolError`: they are about chats, and do not single out this one."""
    exact = _exact([target, *chats], text)
    mine = _found(target, text)
    if target.id in exact:
        twins = [c for c in chats if c.id in exact and _norm(c.title) == _norm(target.title)]
        if twins:
            raise _two_fit([target, *twins])
        return True

    direct = target.kind == ChannelKind.DM
    for name in named:
        words = _tokens(name)
        if not words or _cjk(name) != _cjk(target.title) or (direct and mine):
            continue
        if not any(_in(word, _norm(target.title)) for word in words):
            raise ToolError(NAMES_ANOTHER.format(asked=wrap_workspace_content(name)))

    if mine:
        # A person's name means the direct message: a group holding it has to be named in full.
        rivals = [
            c
            for c in chats
            if mine <= _found(c, text) and (not direct or c.kind == target.kind or c.id in exact)
        ]
        if rivals:
            raise _two_fit([target, *rivals])
        return True

    alike: dict[frozenset[str], list[_Chat]] = {}
    for chat in chats:
        if found := _found(chat, text):
            alike.setdefault(frozenset(found), []).append(chat)
    for found, group in alike.items():
        if (
            len(group) > 1
            and _cjk("".join(found)) == _cjk(target.title)
            and any(re.search(re.escape(word) + _CHAT_WORD, text) for word in found)
        ):
            raise _two_fit(group)
    return False


def _two_fit(chats: list[_Chat]) -> ToolError:
    names = ", ".join(wrap_workspace_content(c.title) for c in chats[:5])
    return ToolError(TWO_FIT.format(names=names))


# --------------------------------------------------------------------------- #
# Reading text                                                                #
# --------------------------------------------------------------------------- #


def _norm(text: str) -> str:
    """Lower case, one width, punctuation as one space."""
    return " ".join(re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text).casefold()).split())


def _cjk(text: str) -> bool:
    return re.search(f"[{_CJK}]", unicodedata.normalize("NFKC", text)) is not None


def _without_body(message: str, body: str) -> tuple[str, list[str]]:
    """The message without the words to be sent: `(normalised, chats it calls by name)`."""

    def keep(match: re.Match) -> str:
        quoted = _norm(next(g for g in match.groups() if g is not None))
        likeness = SequenceMatcher(None, quoted, body)
        # `quick_ratio` is the cheap upper bound: two long, unlike texts are not compared in full.
        same = likeness.quick_ratio() >= 0.6 and likeness.ratio() >= 0.6
        return " " if same else match.group(0)

    raw = _QUOTED.sub(keep, unicodedata.normalize("NFKC", message))
    text = _norm(raw)
    # A very short message is too likely to be part of other words.
    if len(body) >= 6:
        for start, end in reversed(_spans(body, text)):
            text = f"{text[:start]} {text[end:]}"
    named = [name for p in _NAMED for name in p.findall(raw) if not _has_title(body, name)]
    return " ".join(text.split()), named


def _tokens(title: str) -> set[str]:
    return {
        word
        for word in _WORD.findall(_norm(title))
        if word not in _GENERIC and not word.isdigit() and (len(word) > 1 or _cjk(word))
    }


def _in(word: str, text: str) -> bool:
    if _cjk(word):
        # One character is a name only with an honorific after it (林さん).
        pattern = re.escape(word) + (_HONORIFIC if len(word) == 1 else "")
    else:
        pattern = rf"(?<![a-z0-9]){re.escape(word)}(?:s|es|ing|ning)?(?![a-z0-9])"
    return re.search(pattern, text) is not None


def _found(chat: _Chat, text: str) -> frozenset[str]:
    """The words of the chat's name that the text holds."""
    return frozenset(word for word in _tokens(chat.title) if _in(word, text))


def _spans(title: str, text: str) -> list[tuple[int, int]]:
    """Where the whole name stands in the text."""
    name = _norm(title)
    if not name:
        return []
    pattern = re.escape(name)
    if _cjk(name):
        # Japanese is written with and without spaces: デザインレビュー(Web).
        pattern = r"\s?".join(re.escape(char) for char in name.replace(" ", ""))
    else:
        pattern = rf"(?<![a-z0-9]){pattern}(?![a-z0-9])"
    return [match.span() for match in re.finditer(pattern, text)]


def _has_title(text: str, title: str) -> bool:
    return bool(_spans(title, text))


def _exact(chats: list[_Chat], text: str) -> set[str]:
    """The chats named in full. A name that only stands inside a longer one is not."""
    spans = {chat.id: _spans(chat.title, text) for chat in chats}
    every = [span for found in spans.values() for span in found]
    return {
        chat_id
        for chat_id, found in spans.items()
        if any(
            not any(a <= start and end <= b and (b - a) > (end - start) for a, b in every)
            for start, end in found
        )
    }
