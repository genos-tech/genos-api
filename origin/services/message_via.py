"""Whether AI wrote a chat message, as the whole channel may read it (MIP-1570, MIP-3517).

The chat marks a message AI wrote: the official Claude / ChatGPT icon, or a plain "AI". A message is
not read by one person: genos-sockets relays the serialised `Message` unchanged to the whole channel
room, and the chat list serves the same serializer, so nothing can be reduced per viewer on the way
out. What is STORED in `Message.metadata["via"]` is therefore already what everyone may read:

    {"kind": "oauth", "app": "claude" | "chatgpt"}      an official connected app
    {"kind": "oauth"}                                    any other connected app
    {"kind": "api_key", "app": "claude" | "chatgpt"}    an API key an AI app we know used
    {"kind": "api_key"}                                  any other API key
    {"kind": "agent"}                                    Genos's own AI
    (the key is absent)                                  a person, a rule, a timer, older messages

Never a name, a connection id, a key prefix. The kind and family come from the write's source
(`writer_via`, on top of `inbox_via.connected_app_via`).

Who writes it: only server code. The mirror of a task comment (`unified_writer`), the card of a task
or milestone (`task_card_post`), a send or edit through `chat_messages`, and a scheduled report that
used AI (`schedule_delivery`), and a send of a chat draft an app wrote whose text the person
did not change (`chat_drafts.mark_for_sent`). Who cannot: a client. Every path that takes client `metadata` goes
through `without_via` (`_allocate_seq_and_create_message`, the card rewrite, the message edit), and
an edit by a person drops the mark, since the text is theirs now. `for_wire` is the serializer's
second defence: whatever is stored, only the forms above leave the API.

The in-app model never reads this key: `fetch_chat_thread`, `list_my_chats`, the briefing and the
timeline read named keys of `metadata` (`taskCommentId`, `systemNotice`) and nothing else.
"""

from __future__ import annotations

from typing import Any

from origin.middleware.current_user import get_current_source
from origin.services import inbox_via
from origin.views.public.mcp.via_privacy import via_for_viewer

KEY = inbox_via.KEY

#: What Genos's own AI leaves on a message it wrote.
ASSISTANT = {"kind": "agent"}

# The `via` kinds that mean AI wrote the text. `app`, `rule`, `pr_merge` and the rest do not.
_AI_KINDS = ("oauth", "api_key", "agent")


def writer_via() -> dict[str, Any] | None:
    """The mark the write in progress leaves on a message, or None when a person, a rule or a
    timer is writing: a connected app's or an AI app's kind and family, else the bare kind for
    Genos's assistant or any other API key."""
    if (via := inbox_via.connected_app_via()) is not None:
        return via
    source = get_current_source()
    kind = source.get("kind") if isinstance(source, dict) else None
    return {"kind": kind} if kind in _AI_KINDS else None


def without_via(metadata: Any) -> Any:
    """`metadata` minus any `via`; the same object when it has none, and never edited."""
    return inbox_via.without_via(metadata)


def stamped(metadata: Any) -> dict[str, Any]:
    """`metadata` as the write in progress should leave it: any `via` already in it replaced by
    this write's mark, or simply removed when AI is not writing.

    "Replaced", not "kept": the stamp says who wrote the text that is there now."""
    clean = without_via(metadata)
    meta = dict(clean) if isinstance(clean, dict) else {}
    via = writer_via()
    if via is not None:
        meta[KEY] = via
    return meta


def for_wire(metadata: Any) -> Any:
    """`metadata` as the API serves it: a `via` is kept only as the reduced kind and family of an
    AI writer (through `via_for_viewer`, so `SHOW_OAUTH_APP_TO_EVERYONE` acts on what is already
    stored), and anything else under that key is left out. A message with no `via` is returned
    as it is; the input is never edited."""
    if not isinstance(metadata, dict) or KEY not in metadata:
        return metadata
    shown = via_for_viewer(metadata[KEY], None, None)
    rest = {k: v for k, v in metadata.items() if k != KEY}
    if isinstance(shown, dict) and shown.get("kind") in _AI_KINDS:
        return {**rest, KEY: shown}
    return rest
