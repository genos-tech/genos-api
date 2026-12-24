"""Word search over single chat messages (MIP-3747): one result per message, newest first, with
who wrote it. `POST /api/v2/search/` with `per_message`. No AI model is called.

The index only finds candidates. The database says which of them the person may read now and
gives the words and the writer that are shown, so a message deleted, edited or moved since it
was indexed, or a chat left since then, is answered as it is now.

A chat message is indexed with the messages before it (`chat_chunker`), so a candidate may hold
the words only in those. A result therefore needs every word in the message's own text.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from opensearchpy.exceptions import NotFoundError

from origin.models.chat.unified_models import Message
from origin.search_engine import search as engine
from origin.search_engine.chunkers.base import make_snippet
from origin.search_engine.friendly_titles import apply_friendly_titles
from origin.search_engine.opensearch_client import (
    get_client,
    get_index_alias,
    with_query_timeout,
)
from origin.search_engine.quota import get_message_retention_days
from origin.search_engine.search_budget import (
    BudgetClient,
    SearchUnavailable,
    budget_for,
    is_unavailable,
)
from origin.search_engine.text_extraction import extract_text
from origin.services.block_effects import BlockedMark
from origin.services.channel_scope import readable_chats_qs

MAX_LIMIT = 100
# Candidates are read this many at a time, newest first, more than `MAX_LIMIT` as some hold a
# word only in the messages before them; up to `MAX_PAGES` times while results are still short.
POOL = 300
MAX_PAGES = 3
# Words after these, and letters of one word after these, are left out of the query.
MAX_WORDS = 16
MAX_WORD_CHARS = 100
# The body as typed, with English word forms, and with the words of languages without spaces.
_FIELDS = ("search_text", "search_text.en", "search_text.icu", "search_text.ja")
# What a snippet shows around the first match.
_SNIPPET_CHARS = 250
_SNIPPET_PAD = 30
_LATIN = "0-9A-Za-zÀ-ɏ"
# The parts of a typed word that the analyzers take apart, such as "MIP" and "739".
_TOKEN = re.compile(r"[^\W_]+")
# One letter with the marks that belong to it, such as a voiced sound of Japanese.
_LETTER = re.compile("(?s).[\u0300-\u036f\u3099\u309a\uff9e\uff9f]*")
# What an English word form adds to the word.
_ENDINGS = re.compile(r"s|es|d|ed|ings?|ers?|ly|ments?|(?:at)?ions?|[b-df-hj-np-tv-z](?:ed|ing)")
_LONGEST_ENDING = len("ations")


def words_of(query: str) -> list[str]:
    """The words a result must have. A run without spaces, such as Japanese, is one word."""
    words = [w[:MAX_WORD_CHARS] for w in query.split()]
    return [w for w in words if any(c.isalnum() for c in w)][:MAX_WORDS]


def _clauses(words: list[str]) -> list[dict]:
    """One clause per word, so each must be there. The last one may be unfinished."""
    out = []
    for i, word in enumerate(words):
        match = {"query": word, "fields": list(_FIELDS), "type": "phrase"}
        if i == len(words) - 1 and not engine._cjk_chars(word):
            match["type"] = "phrase_prefix"
            match["max_expansions"] = engine._PREFIX_MAX_EXPANSIONS
        out.append({"multi_match": match})
    return out


def _candidates(client, query_filter: list[dict], words: list[str], after=None) -> list[dict]:
    body = {
        "size": POOL,
        "track_total_hits": False,
        "_source": {
            "includes": [
                "chat_message_id",
                "chat_id",
                "chat_type",
                "thread_id",
                "project_id",
                "title",
            ]
        },
        "query": {"bool": {"must": _clauses(words), "filter": query_filter}},
        "sort": [{"created_at": {"order": "desc"}}, {"chunk_id": {"order": "desc"}}],
        "highlight": {
            "pre_tags": [engine._HIGHLIGHT_PRE],
            "post_tags": [engine._HIGHLIGHT_POST],
            "fields": {field: {"number_of_fragments": 0} for field in _FIELDS},
        },
    }
    if after:
        body["search_after"] = after
    try:
        response = client.search(index=get_index_alias(), body=body)
    except NotFoundError:
        return []
    except Exception as error:
        if is_unavailable(error):
            raise SearchUnavailable() from error
        raise
    return response.get("hits", {}).get("hits", [])


def _fold(text: str) -> str:
    """The same letters in another width or case are the same letters."""
    return unicodedata.normalize("NFKC", text).casefold()


def _placed(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`text` folded, and for each place in that the letter of `text` it comes from."""
    folded, places = [], []
    for letter in _LETTER.finditer(text):
        same = _fold(letter.group())
        folded.append(same)
        places.extend([letter.span()] * len(same))
    return "".join(folded), places


def _place(folded: str, part: str, *, whole: bool) -> int:
    """Where `part` is in `folded`, or -1. Latin letters must start a word there, and with
    `whole` end it too."""
    if engine._cjk_chars(part):
        return folded.find(part)
    end = f"(?![{_LATIN}])" if whole else ""
    found = re.search(f"(?<![{_LATIN}]){re.escape(part)}{end}", folded)
    return found.start() if found else -1


def _is_form(term: str, word: str, folded: str) -> bool:
    """Whether `term`, a word of the message `folded` that the analyzers matched, is another form
    of the typed `word`."""
    if engine._cjk_chars(word):
        # A word ending in hiragana inflects there: the part before it stays, and hiragana
        # follows it again.
        stem = re.match(r"[^ぁ-ゟ]*", word).group()
        if stem and stem != word:
            inflected = re.search(re.escape(stem) + r"(?![^ぁ-ゟ])", folded)
            return term.startswith(stem) and bool(inflected)
        # A noun differs at most by its last character (a long vowel mark).
        return len(term) >= max(2, len(word) - 1) and word.startswith(term)
    return bool(_stems(term) & _stems(word))


def _stems(word: str) -> set[str]:
    """What an English word can be a form of, itself among them."""
    word = re.sub(r"ie[sd]$", "y", word)
    ends = range(max(2, len(word) - _LONGEST_ENDING), len(word))
    stems = {word} | {word[:i] for i in ends if _ENDINGS.fullmatch(word[i:])}
    return stems | {stem[:-1] for stem in stems if len(stem) > 2 and stem.endswith("e")}


def _matched(text: str, words: list[str], terms: list[str]) -> list[str] | None:
    """What was found in `text`, folded, or None when one of the words is not in it."""
    folded = _fold(text)
    there = [t for t in (_fold(t) for t in terms) if t and _place(folded, t, whole=True) >= 0]
    typed = [token for word in words for token in _TOKEN.findall(_fold(word))]
    marks = set()
    for i, token in enumerate(typed):
        forms = [t for t in there if _is_form(t, token, folded)]
        # Only the last one may be unfinished.
        if _place(folded, token, whole=i < len(typed) - 1) >= 0:
            forms.append(token)
        if not forms:
            return None
        marks.update(forms)
    return sorted(marks, key=lambda m: (-len(m), m))


def _as_written(text: str, marks: list[str]) -> list[str]:
    """The marks as the message has them (such as in full width), longest first, to mark there."""
    folded, places = _placed(text)
    found = set()
    for mark in marks:
        at = _place(folded, mark, whole=False)
        if at >= 0:
            found.add(text[places[at][0] : places[at + len(mark) - 1][1]].lower())
    return sorted(found, key=lambda m: (-len(m), m))


def _passage(text: str, marks: list[str]) -> str:
    """The text on one line, or for a long one the part around the first mark."""
    line = " ".join(text.split())
    if len(line) <= engine._MATCH_SNIPPET_MIN_TEXT:
        return line
    folded, places = _placed(line)
    at = [p for p in (_place(folded, m, whole=False) for m in marks) if p >= 0]
    start = max(0, places[min(at)][0] - _SNIPPET_PAD) if at else 0
    start = min(start, len(line) - _SNIPPET_CHARS)
    if start <= 0:
        return make_snippet(line)
    start = engine._snap_to_space(line, start)
    end = min(len(line), start + _SNIPPET_CHARS)
    if end < len(line):
        end = engine._snap_to_space(line, end)
    return "… " + line[start:end].strip() + (" …" if end < len(line) else "")


def _messages(ids: list, channel_ids, user_id: str, cutoff) -> dict:
    """The messages among `ids` that the person may read now, by id. One query."""
    rows = Message.seen_by(user_id).filter(
        id__in=ids, channel_id__in=channel_ids, deleted_at__isnull=True
    )
    if cutoff is not None:
        rows = rows.filter(ts_sent_at__gte=cutoff)
    rows = rows.select_related("sender").only(
        "id",
        "channel_id",
        "body",
        "thread_root_id",
        "is_thread_reply",
        "reply_count",
        "ts_sent_at",
        "ts_updated_at",
        "undelivered",
        "sender__id",
        "sender__username",
    )
    return {str(row.id): row for row in rows}


def _result(source: dict, message: Message, text: str, marks: list[str]) -> dict:
    # A thread's first message carries its own id here, as in the other chat rows.
    if message.is_thread_reply:
        thread = str(message.thread_root_id)
    else:
        # The index says so, or the row does for a first reply written since.
        thread = source.get("thread_id") or (str(message.id) if message.reply_count else None)
    entity = f"{source.get('chat_type')}:{source.get('chat_id')}"
    return {
        "entity_type": "chat",
        "entity_id": f"{entity}:thread:{thread}" if thread else entity,
        # A placeholder; `apply_friendly_titles` puts the chat's name for this reader.
        "title": source.get("title"),
        "chat_type": source.get("chat_type"),
        "chat_id": source.get("chat_id"),
        "thread_id": thread,
        "message_id": str(message.id),
        "is_thread_reply": message.is_thread_reply,
        "project_id": source.get("project_id"),
        "snippet": _passage(text, marks),
        "matched_terms": _as_written(text, marks),
        "sender_id": str(message.sender_id) if message.sender_id else None,
        "sender_name": message.sender.username if message.sender_id else None,
        "sent_at": message.ts_sent_at.isoformat(),
        "updated_at": message.ts_updated_at.isoformat(),
    }


def search_messages(
    *,
    query: str,
    team_id: str,
    user_id: str,
    channel=None,
    limit: int = 20,
    project_ids: list[str] | None = None,
    exclude_project_ids: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """The newest `limit` messages that have every word of `query`.

    `channel` limits it to one chat, which the caller has checked the person may read
    (`can_read_chat`); `team_id` is then that chat's team, which its index rows carry. Without it
    the search is over the chats of `team_id` the person may read.

    `has_more`: there may be older messages that fit too.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
    words = words_of(query)
    if not words:
        return {"query": query, "results": [], "has_more": False, "per_message": True}

    days = get_message_retention_days(user_id)
    cutoff = None if days is None else datetime.now(timezone.utc) - timedelta(days=days)
    query_filter = engine._build_filter(
        team_id,
        user_id,
        ["chat"],
        date_from,
        date_to,
        mode="typeahead",
        chat_retention_cutoff=cutoff.isoformat() if cutoff else None,
        project_ids=project_ids,
        exclude_project_ids=exclude_project_ids,
    )
    # The other chunk of a chat is a whole thread as one text, which is no message.
    query_filter.append({"term": {"chunk_type": "chat_message"}})
    if channel is not None:
        query_filter.append({"term": {"chat_id": str(channel.id)}})

    client = BudgetClient(
        with_query_timeout(get_client(), for_agent=False), budget_for(for_agent=False)
    )
    channel_ids = [channel.id] if channel else readable_chats_qs(team_id, user_id).values("id")

    results: list[dict] = []
    blocked = BlockedMark(user_id)
    seen: set[str] = set()
    after = None
    more = False
    for _page in range(MAX_PAGES):
        hits = _candidates(client, query_filter, words, after)
        ids = [h["_source"].get("chat_message_id") for h in hits]
        messages = _messages([i for i in ids if i], channel_ids, user_id, cutoff)
        for hit, message_id in zip(hits, ids):
            message = messages.get(str(message_id))
            # A message that got or lost its thread since it was indexed can be there twice.
            if message is None or str(message.id) in seen:
                continue
            seen.add(str(message.id))
            text = extract_text(message.body)
            terms = engine._extract_matched_terms(hit.get("highlight"))
            marks = _matched(text, words, terms)
            if marks is None:
                continue
            if len(results) == limit:
                more = True
                break
            row = _result(hit["_source"], message, text, marks)
            row.update(blocked(message.sender_id))
            results.append(row)
        # A full page means there are older candidates still.
        more = more or len(hits) >= POOL
        if len(results) == limit or len(hits) < POOL:
            break
        after = hits[-1].get("sort")

    apply_friendly_titles(results, user_id)
    return {"query": query, "results": results, "has_more": more, "per_message": True}
