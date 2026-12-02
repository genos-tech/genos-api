"""`GET /api/v3/channels/changed/?since=ISO`: which of my chats have anything newer than `since`.

A reconnecting tab used to ask each of its chats for a delta, two calls per chat (messages, then thread
replies), one chat after another, even when nothing had changed (MIP-2734). This answers for all of them in
ONE query, so the realtime service asks only about the chats it names.

It only ever says "ask about this one" or "nothing to ask": the data itself still comes from the per-chat delta
views, which keep checking membership, retention and everything else. So the worst a wrong answer here can do
is cost a call (a chat named that had nothing) or, if it named too FEW, a missed update. It therefore names a
chat when ANY of the things those delta views read moved after `since`:

  * a message row (a top-level message, a thread reply, a soft-delete: `ts_updated_at`);
  * a reaction on one of its messages (`ts_updated_at`);
  * a message that left the chat (`MessageMovedAway.moved_at`, with the same 5-minute overlap the delta view
    uses, so its tombstone is never missed).

`all: true` means "do not trust the list": no `since`, an unparseable one, or one older than the catastrophic-delta
age (the per-chat views answer those as a full reload). The caller then asks about every chat, as before.

`server_time` is captured BEFORE the query, like every delta endpoint (views/utils/incremental.py): a write that
commits during the query is later than it, so the next sync, which uses it, sees the write.
"""

from django.db.models import Exists, OuterRef
from rest_framework.response import Response

from origin.models.chat.unified_models import Message, MessageMovedAway, MessageReaction
from origin.services.channel_scope import user_channels_qs
from origin.services.moved_messages import _COMMIT_OVERLAP
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.incremental import capture_server_time, is_since_too_old, parse_since


class ChannelsChangedView(AuthenticatedAPIView):
    def get(self, request):
        server_time = capture_server_time()
        since = parse_since(request)
        if since is None or is_since_too_old(since):
            return Response(
                {"server_time": server_time.isoformat(), "all": True, "channel_ids": []}
            )

        newer_message = Message.objects.filter(channel=OuterRef("pk"), ts_updated_at__gt=since)
        newer_reaction = MessageReaction.objects.filter(
            message__channel=OuterRef("pk"), ts_updated_at__gt=since
        )
        moved_away = MessageMovedAway.objects.filter(
            channel=OuterRef("pk"), moved_at__gt=since - _COMMIT_OVERLAP
        )
        ids = (
            user_channels_qs(request.user)
            .select_related(None)
            .filter(Exists(newer_message) | Exists(newer_reaction) | Exists(moved_away))
            .order_by()
            .values_list("id", flat=True)
        )
        return Response(
            {
                "server_time": server_time.isoformat(),
                "all": False,
                "channel_ids": [str(pk) for pk in ids],
            }
        )
