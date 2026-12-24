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
    uses, so its tombstone is never missed);
  * something only the caller reads on a message (`undelivered.own_change_q`), which moves no
    `ts_updated_at`. A query of its own, so that it uses the small index of those rows.

`known_ids` lists every chat the caller is in, so a caller can tell "unchanged" (named in `known_ids`, not in
`channel_ids`) from "not one of yours" (named in neither: ask the per-chat view, which answers 404).

`all: true` means "do not trust the list": no `since`, an unparseable one, or one older than the catastrophic-delta
age (the per-chat views answer those as a full reload). The caller then asks about every chat, as before.

`server_time` is captured BEFORE the query, like every delta endpoint (views/utils/incremental.py): a write that
commits during the query is later than it, so the next sync, which uses it, sees the write.
"""

from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q
from rest_framework.response import Response

from origin.models.chat.unified_models import Message, MessageReaction, seen_q
from origin.services.channel_scope import user_channels_qs
from origin.services.moved_messages import moved_since
from origin.services.undelivered import own_change_q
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

        newer_message = Message.seen_by(request.user.id).filter(
            channel=OuterRef("pk"), ts_updated_at__gt=since
        )
        newer_reaction = MessageReaction.objects.filter(
            seen_q(request.user.id, "message__"),
            message__channel=OuterRef("pk"),
            ts_updated_at__gt=since,
        )
        moved_away = moved_since(since).filter(channel=OuterRef("pk"))
        own_change = Message.seen_by(request.user.id).filter(
            own_change_q(request.user.id, since), channel=OuterRef("pk")
        )
        rows = (
            user_channels_qs(request.user)
            .select_related(None)
            .annotate(
                changed=ExpressionWrapper(
                    Q(Exists(newer_message))
                    | Q(Exists(newer_reaction))
                    | Q(Exists(moved_away))
                    | Q(Exists(own_change)),
                    output_field=BooleanField(),
                )
            )
            .order_by()
            .values_list("id", "changed")
        )
        known = [(str(pk), bool(changed)) for pk, changed in rows]
        return Response(
            {
                "server_time": server_time.isoformat(),
                "all": False,
                "channel_ids": [pk for pk, changed in known if changed],
                # Every chat the caller is in, changed or not. The realtime service may skip only a chat
                # named here and unchanged; one it is not named in (the caller left it, it was deleted)
                # still goes to the per-chat view, whose 404 tells the client to drop it.
                "known_ids": [pk for pk, _ in known],
            }
        )
