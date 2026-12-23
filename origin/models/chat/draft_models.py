"""A chat message kept for one person until they send or discard it (MIP-3525).

A draft is private to its owner: it is not a message, nobody else reads it, it is not indexed and
the assistant does not see it. One waits per chat and one per thread; it lasts 7 days at most.
The rules live in `services/chat_drafts.py`, which is the only writer.
"""

from __future__ import annotations

import uuid

from django.db import models

from origin.models.chat.unified_models import Channel, Message
from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.user_models import CustomUser


class ChatDraft(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="+")
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="+")
    # Null for the chat's own draft; the thread's first message for a thread's draft.
    thread_root = models.ForeignKey(
        Message, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    # The message as it would be sent: the same block JSON as `Message.body`, and its plain text.
    body = models.JSONField()
    body_text = models.TextField(blank=True, default="")
    # Which app wrote it, as a short slug (`claude`, `chatgpt`); empty when the app is not known.
    app = models.CharField(max_length=32, blank=True, default="")
    # The credential it came through. The draft ends with it.
    api_key = models.ForeignKey(
        ApiKey, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    mcp_connection = models.ForeignKey(
        McpConnection, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    expires_at = models.DateTimeField(db_index=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "chat_draft"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "channel"],
                condition=models.Q(thread_root__isnull=True),
                name="uniq_chat_draft_per_chat",
            ),
            models.UniqueConstraint(
                fields=["user", "channel", "thread_root"],
                condition=models.Q(thread_root__isnull=False),
                name="uniq_chat_draft_per_thread",
            ),
        ]

    def __str__(self) -> str:
        # The id only: never the text.
        return f"ChatDraft({self.id})"
