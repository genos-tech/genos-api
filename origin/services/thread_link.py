"""Which chat thread a task was made from.

A chat thread (DM/GM/MDM) can be the origin of any number of tasks and milestones (MIP-653: a
thread about one feature becomes a task in each project that works on it). The link is stored on
the task (`TaskMaster.chat_id` / `thread_id`; a milestone's on its backing task), so nothing here
or in the database limits how many tasks name one thread, and two people making one at the same
moment both succeed.

`chat_id` / `thread_id` are the v3 Channel / Message UUIDs stored as opaque CharFields (legacy
rows hold ints); comparison is by exact string match, as in `GetTaskByThreadIdView`.

A link may only name a chat the writer can read (`thread_link_is_unreadable`, MIP-1314). The
ids come from the request body, so without it a project member could attach a task to the
thread of a chat they are not in, and that thread would show a task nobody there put on it.
"""

import uuid

from origin.models.chat.unified_models import Channel, Message
from origin.services.channel_scope import can_read_chat

# The one refusal text of every writer, so none of them can tell a caller why.
THREAD_NOT_FOUND = "Thread not found."


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def thread_link_is_unreadable(user_id, team_id, chat_id, thread_id) -> bool:
    """True when `user_id` may not link a task of `team_id` to this chat / thread.

    Only ids that name a v3 chat or message are judged. No ids, or the numbers and `-1` that
    rows from before chat v3 hold, join to nothing (lines and the by-thread lookup read UUIDs
    only), so they stay accepted as they were. Anything that does name a chat must be one the
    writer can read in the task's team (`can_read_chat`: member, or on the project for a
    project chat, and the chat is in the team's list), and a thread must sit in that chat. A
    chat or message that does not exist counts as unreadable, so the three cases a caller
    could tell apart (missing, someone else's, another team's) have one answer.
    """
    chat_uuid = _uuid_or_none(chat_id)
    thread_uuid = _uuid_or_none(thread_id)
    if chat_uuid is None and thread_uuid is None:
        return False
    channel = None
    if chat_uuid is not None:
        channel = Channel.objects.filter(id=chat_uuid).first()
        if channel is None:
            return True
    if thread_uuid is not None:
        message = Message.seen_by(user_id).filter(id=thread_uuid).select_related("channel").first()
        if message is None:
            return True
        if channel is None:
            channel = message.channel
        elif message.channel_id != channel.id:
            return True
    return not can_read_chat(channel, team_id, user_id)
