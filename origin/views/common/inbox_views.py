from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import ACTIVITY_INBOX_ITEM_TYPES, InboxItems
from origin.models.common.team_models import *
from origin.models.project.prj_models import *
from origin.serializers.common.inbox_serializers import *
from origin.services import block_effects, inbox_ai, inbox_via, realtime_push
from origin.services.deleted_account_channel_owners import join_request_receiver
from origin.services.external_grants import (
    active_grants_for_object,
    belongs_without_a_share,
    grant_admitting,
    lock_shares,
)
from origin.services.hidden_scope import channel_hidden_from, visible_projects_q
from origin.services.inbox_rows import update_inbox_rows
from origin.services.request_notices import tell_approved, tell_rejected
from origin.services.share_roles import view_only_channel_response, view_only_note_response
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.forged_fields import refuse_forged_fields, stored_values
from origin.views.utils.inbox_approval import (
    JOIN_GM_REQUEST,
    NOTE_ACCESS_REQUEST,
    REQUEST_PENDING,
    REQUEST_TYPES,
    already_answered,
    answered_elsewhere,
    is_still_open,
    load_approvable_item,
    locked,
    mark_approved,
    put_may_answer,
    refuse_or_repeat,
)
from origin.views.utils.incremental import (
    build_delta_response,
    capture_server_time,
    check_since,
)
from origin.views.utils.note_role import ROLE_VIEWER, get_effective_role, get_explicit_role
from origin.views.utils.request_validators import as_int, as_uuid, body_object, require_fields
from origin.views.utils.scope_guards import is_guest, is_team_member

# Columns of an inbox item that `PUT /inbox/` never changes (MIP-1018).
INBOX_SERVER_OWNED_FIELDS = (
    "team",
    "sender",
    "receiver",
    "item_type",
    "item_body",
    "item_optionals",
    "is_deleted",
)


#############################
# Team Master views
#############################
def _require_team(request, team_id):
    """`None` when the caller belongs to `team_id`, else a 404 `Response`.

    A join REQUEST is the one place a non-member legitimately writes into
    a team, so `InboxItemForJoinTeamRequestView` deliberately does not
    call this — asking to join is the whole point of that endpoint. Every
    other create path here is a member acting inside their own team.
    """
    if not team_id:
        return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
    if not is_team_member(team_id, request.user.id) and not is_guest(team_id, request.user.id):
        return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
    return None


def _notice_receiver(request, team_id, raw):
    """The user a notice from the caller may be addressed to in `team_id`, as a UUID, or None.

    `receiver_id` was any id at all: a person in no team of the caller's, a UUID that names
    nobody, `null` (an item addressed to no one). The sender is the caller, so this is not a
    forgery, but it let anyone push a notice with a body of their choosing, and a web push
    for it, to a stranger. A notice goes to:

    * the caller (the sockets service files "your request was sent" this way);
    * a member of the team, or a guest in it (the approval notices and "added to" notices);
    * the person who sent the caller a join or access request in this team, whether they
      are in the team or not (the rejection of a join-team request is a notice to someone
      who is by definition not a member yet).

    Malformed, unknown and out-of-reach all answer the same, so nothing says which users exist.
    """
    receiver = as_uuid(raw)
    if receiver is None:
        return None
    if receiver == as_uuid(request.user.id):
        return receiver
    if is_team_member(team_id, receiver) or is_guest(team_id, receiver):
        return receiver
    asked_the_caller = InboxItems.objects.filter(
        team_id=team_id,
        sender_id=receiver,
        receiver=request.user,
        item_type__in=REQUEST_TYPES,
    ).exists()
    return receiver if asked_the_caller else None


# A page of the inbox. Opt-in: a request with no `cursor` and no `limit` returns
# the whole inbox, exactly as before (MIP-806).
_INBOX_PAGE_DEFAULT = 200
_INBOX_PAGE_MAX = 500


def _inbox_cursor(raw):
    """The `item_id` to continue after, or `None` for absent OR unreadable input.

    `item_id` is an auto-increment primary key: unique and totally ordered, so
    unlike the roster and the activity feed there are no ties to break and no
    collation to match. An unreadable cursor is the first page, never a 500 and
    never a page that silently starts somewhere else."""
    if raw in (None, ""):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _inbox_page_size(request) -> int:
    try:
        wanted = int(request.GET.get("limit", _INBOX_PAGE_DEFAULT))
    except (TypeError, ValueError):
        return _INBOX_PAGE_DEFAULT
    return max(1, min(wanted, _INBOX_PAGE_MAX))


class InboxItemView(AuthenticatedAPIView):
    """Inbox items.

    ⚠️ **The sender is the authenticated user, never a body field.**
    Every create path here used to read `request.data["sender_id"]`
    verbatim, so any authenticated user could post an item claiming to be
    from anyone, to anyone, in any team.

    That is not a disclosure bug — it is a spoofing primitive. Inbox
    items render as "<name> wants to join your project" with an
    Approve button, so a forged sender is a phishing message delivered
    inside the product, wearing a colleague's name, in the surface people
    trust precisely because it is inside the product.

    `receiver` stays a body field: addressing a message to somebody is
    the point. `team` likewise — but see the membership guard below,
    because addressing one into a team you have nothing to do with is
    not.
    """

    def post(self, request):
        body = body_object(request)
        if res := _require_team(request, body.get("team_id")):
            return res
        # Only notices are made here. A request (join team, project, GM, ...)
        # is what an approval acts on, and it has its own endpoint that decides
        # who it goes to: letting the caller pick the type and the receiver
        # here is how a user approved their own "request" into someone else's
        # team (MIP-940).
        if str(body.get("item_type")) != "0":
            return Response(
                {"error": "Only notices (item_type 0) can be created here."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # `receiver_id` and `item_body` were read as `[...]`: a KeyError (500) when missing.
        if res := require_fields(body, "receiver_id", "item_body"):
            return res
        receiver_id = _notice_receiver(request, body["team_id"], body["receiver_id"])
        if receiver_id is None:
            return Response(
                {"error": "receiver_id must be a member of the team."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = {
            "team": body["team_id"],
            "sender": request.user.id,
            "receiver": receiver_id,
            "item_body": body["item_body"],
            "item_type": 0,
            # Optional, unlike the joinXRequest/ endpoints where it's the
            # required routing payload. This endpoint used to drop it on the
            # floor: callers could send `item_optionals` and it silently never
            # persisted, which is why every activity row has null optionals
            # and an activity card can't link to the project/GM it names.
            "item_optionals": body.get("item_optionals"),
            "is_read": False,
        }

        # One notice of the same words: when it is there, the answer is that row, so a
        # caller can deliver it (MIP-3617).
        existing = (
            InboxItems.objects.filter(
                team=data["team"],
                sender=data["sender"],
                receiver=data["receiver"],
                item_body=data["item_body"],
                item_type=data["item_type"],
                is_deleted=False,
            )
            .order_by("-item_id")
            .first()
        )
        already_exist = existing is not None

        serializer = InboxItemsSerializer(data=data)
        if serializer.is_valid():
            if existing is None:
                item = serializer.save()
                # Web-push the receiver that a new inbox item arrived.
                from origin.services.webpush_dispatch import schedule_push_for_inbox_item

                schedule_push_for_inbox_item(item)
                row = serializer.data
            else:
                # The echo of a send, so unread: whether the receiver has read it is theirs.
                row = {**InboxItemsSerializer(existing).data, "is_read": False}
                row["item_optionals"] = inbox_via.optionals_for_viewer(
                    existing.item_optionals,
                    sender_id=existing.sender_id,
                    viewer_id=existing.receiver_id,
                )
            return Response(
                {
                    "wsType": "inbox",
                    "alreadyExist": already_exist,
                    "data": {
                        "itemId": row.get("item_id", None),
                        "itemBody": row.get("item_body", None),
                        "itemType": row.get("item_type", None),
                        "isRead": row.get("is_read", None),
                        "tsSent": row.get("ts_created_at", None),
                        **echo_sender_keys(request.user, row.get("receiver")),
                        # Echoed so the caller can hand the socket-delivered
                        # payload the same shape a later GET returns. The
                        # sockets handlers copy this dict straight into their
                        # `send()` body, and the client stores that verbatim —
                        # so a field missing here is a field the live item
                        # lacks until the next full refetch.
                        "itemOptionals": row.get("item_optionals", None),
                    },
                    "receiver": row.get("receiver", None),
                    **block_effects.quiet_mark(request, existing or item),
                },
                status=status.HTTP_201_CREATED,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)

    @transaction.atomic
    def put(self, request):
        team_id = request.data.get("team_id")
        item_id = request.data.get("item_id")

        if team_id is None or item_id is None:
            return Response(
                {"error": "team_id and item_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # An inbox item belongs to its RECEIVER. Without this filter,
        # anyone could mark another person's items read — or flip a
        # pending request to rejected, which silently answers it on their
        # behalf. Scoping the fetch is both the check and the lookup.
        # Locked from the read to the save: the save writes every column, the answer included.
        inbox_item = (
            InboxItems.objects.select_for_update()
            .filter(team=team_id, item_id=item_id, receiver=request.user)
            .first()
        )
        if inbox_item is None:
            return Response({"error": "Inbox item not found."}, status=status.HTTP_404_NOT_FOUND)

        # The receiver may mark the item read and answer a request (the sockets
        # approve/reject handlers send `is_read` and `request_status`) and
        # nothing else. The whole body used to reach a partial `__all__`
        # serializer, so the receiver could re-address the item to anyone, rewrite
        # its sender, body, type or routing ids, or delete it: a spoofed item
        # planted in another person's inbox, past the sender check on create.
        # A value that is the item's own is accepted and unused; any other is a 400.
        if res := refuse_forged_fields(
            request.data, stored_values(inbox_item, INBOX_SERVER_OWNED_FIELDS)
        ):
            return res
        update_data = {
            key: request.data.get(key)
            for key in ("is_read", "request_status")
            if key in request.data
        }
        # Remove None values from the updated_data if it's None
        if "is_read" in update_data:
            if update_data["is_read"] is not None:
                update_data["is_read"] = bool(update_data.pop("is_read"))

        # A request is answered once. The same answer again is accepted: genos-sockets sends
        # it after the approval call, which has already written it.
        # The reply then says `answeredNow: false`, so the requester is told once.
        answer = update_data.get("request_status")
        repeated = answer is not None and answer == inbox_item.request_status
        if answer is not None and not repeated:
            if not is_still_open(inbox_item):
                return already_answered()
            if not put_may_answer(inbox_item.item_type, answer):
                return answered_elsewhere()

        serializer = InboxItemsSerializer(inbox_item, data=update_data, partial=True)
        if serializer.is_valid():
            serializer.save()
            if answer == "rejected" and not repeated:
                tell_rejected(inbox_item, request.user)
            # The requester of a join or access request is told by this API.
            notice_sent = answer is not None and inbox_item.item_type in REQUEST_TYPES
            # The sockets service rebuilds the pushed card from this answer, and the client
            # replaces its stored row with it: without the sender the answered card would lose its
            # face (MIP-2182). The reader is the receiver, so only the sender can be named. This
            # answer is the model's own fields, where `sender` is already the raw user id the
            # handlers read back, so the person goes under `senderProfile` instead.
            keys = sender_keys(inbox_item)
            return Response(
                {
                    **serializer.data,
                    "senderId": keys["senderId"],
                    "senderProfile": keys["sender"],
                    **({"answeredNow": False} if repeated else {}),
                    **({"noticeSent": True} if notice_sent else {}),
                },
                status=status.HTTP_200_OK,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        team_id = request.GET.get("team_id")
        # The receiver is the CALLER, always. This used to be read from
        # the query string and used verbatim as `receiver=`, so naming
        # someone else's id returned their inbox: join/approve requests,
        # note-access requests and the `itemOptionals` payloads that go
        # with them. Still accepted as a parameter because the client
        # sends it, but only to be checked for agreement.
        user_id = str(request.user.id)

        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        claimed = request.GET.get("user_id")
        if claimed and str(claimed) != user_id:
            return Response(
                {"error": "Only the data owner can request."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Snapshot server time BEFORE the query. See utils/incremental.py.
        server_time = capture_server_time()
        since, force_full = check_since(request)

        # `select_related("sender")`: each card's sender rides on the same query (no query per item).
        qs = InboxItems.objects.filter(Q(team_id=team_id, receiver=user_id)).select_related(
            "sender"
        )
        if since is None:
            # Full load: hide soft-deleted rows.
            qs = qs.filter(is_deleted=False)
        else:
            # Incremental: include soft-deleted rows so the client can
            # apply tombstones, and bound to anything that has changed
            # since the last checkpoint.
            qs = qs.filter(ts_updated_at__gt=since)

        # Paging is opt-in: with neither `cursor` nor `limit` this is the whole
        # inbox, as it has always been (MIP-806). Ordered by the primary key so
        # a page boundary is exact.
        if since is None:
            qs = block_effects.shown_inbox(qs, request.user.id)
        else:
            qs = block_effects.with_hidden(qs, request.user.id)
        paged = "cursor" in request.GET or "limit" in request.GET
        after = _inbox_cursor(request.GET.get("cursor"))
        page_size = _inbox_page_size(request)
        if paged:
            qs = qs.order_by("item_id")
            if after is not None:
                qs = qs.filter(item_id__gt=after)
            # One past the page, to know whether another follows without a COUNT.
            qs = qs[: page_size + 1]
        rows = list(qs)
        has_more = paged and len(rows) > page_size
        if has_more:
            rows = rows[:page_size]

        # The AI source (digest on or off, the schedule and whether it is paused) of the items
        # that spent AI usage (MIP-1209): one query for all of them, additive.
        ai_sources = inbox_ai.sources_public(request.user, rows)
        items = []
        for item in rows:
            hidden = getattr(item, "hidden_by_block", False)
            entry = {
                "itemId": item.item_id,
                "itemBody": [] if hidden else item.item_body,
                "itemType": item.item_type,
                "isRead": item.is_read,
                "requestStatus": item.request_status,
                "isDeleted": item.is_deleted or hidden,
                "tsSent": item.ts_created_at,
                # Who the card is about (MIP-2181): the person who sent it, so every card can show
                # their face without reading the body. Both null for a row nobody sent (digest,
                # report, trial notice) and for a system account. The receiver already reads this
                # person's name in the body; there is no email here.
                **sender_keys(item),
                # Request routing payload (e.g. note-access items carry
                # note_type/note_id/note_title so the client can open the
                # referenced note). Null for plain activity items.
                # The connected app's `via`, if any, as this reader may see it (MIP-1569).
                "itemOptionals": block_effects.without_answer(
                    inbox_via.optionals_for_viewer(
                        item.item_optionals, sender_id=item.sender_id, viewer_id=request.user.id
                    )
                ),
            }
            if item.item_id in ai_sources:
                entry["aiSource"] = ai_sources[item.item_id]
            items.append(entry)

        body = build_delta_response({"items": items}, server_time, force_full_reload=force_full)
        if paged:
            # Additive keys; absent on an unpaged request, which is unchanged.
            body["has_more"] = has_more
            body["next_cursor"] = str(rows[-1].item_id) if has_more else None
        return Response(body, status=status.HTTP_200_OK)


class InboxMarkReadView(AuthenticatedAPIView):
    """`POST /inbox/mark-read/`: mark the caller's Activities read in one call (MIP-1627).

    `{team_id, scope: "activities", up_to_item_id}`. Only the Activities half: a request is
    something somebody is waiting on, and "read" must not make a pending one look dealt with.
    `up_to_item_id` is the newest item the client had when the button was pressed, so a row that
    arrived since, and was never on screen, stays unread. The rows are the CALLER's own (the
    receiver filter is the check, as in `PUT /inbox/`) and the team's.

    `QuerySet.update()` does not run `auto_now`, so `ts_updated_at` is set here: the member's
    other devices find the change through the delta sync, which is bounded by it.
    """

    def post(self, request):
        data = body_object(request)
        team_id = as_uuid(data.get("team_id"))
        if team_id is None:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if data.get("scope") != "activities":
            return Response(
                {"error": 'scope must be "activities".'}, status=status.HTTP_400_BAD_REQUEST
            )
        up_to = as_int(data.get("up_to_item_id"))
        if up_to is None or up_to < 0:
            return Response(
                {"error": "up_to_item_id is required."}, status=status.HTTP_400_BAD_REQUEST
            )
        if res := _require_team(request, team_id):
            return res

        unread = InboxItems.objects.filter(
            team_id=team_id,
            receiver=request.user,
            item_type__in=ACTIVITY_INBOX_ITEM_TYPES,
            item_id__lte=up_to,
            is_read=False,
            is_deleted=False,
        )
        # A notice a block hides was not on screen either.
        updated = block_effects.shown_inbox(unread, request.user.id).update(
            is_read=True, ts_updated_at=timezone.now()
        )
        if updated:
            realtime_push.push_inbox_changed(request.user.id, team_id)
        return Response({"updated": updated}, status=status.HTTP_200_OK)


class InboxItemForJoinTeamRequestView(AuthenticatedAPIView):
    def post(self, request):
        # A body missing any of these was a KeyError 500, and a `team_id`
        # that is not a UUID a ValidationError 500 (MIP-1014). Now the first
        # is a 400, and a team id that names no team is the "Team not
        # found." below whatever its shape.
        body = body_object(request)
        if any(field not in body for field in ("team_id", "item_body", "item_optionals")):
            return Response(
                {"error": "team_id, item_body and item_optionals are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        team_id = body["team_id"]
        try:
            team_owner_id = list(
                TeamMaster.objects.filter(team_id=team_id, is_deleted=False)
                .exclude(owner__isnull=True)
                .values_list("owner__id", flat=True)
            )
        except (ValueError, ValidationError):
            team_owner_id = []
        if not team_owner_id:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        data = {
            "team": team_id,
            "sender": request.user.id,
            "receiver": team_owner_id[0],  # Send to the team owner
            "item_body": body["item_body"],
            "item_type": 1,  # Always: the approval refuses anything else
            "item_optionals": body["item_optionals"],
            "is_read": False,
        }

        # Only block on outstanding (pending) requests. After leave →
        # rejoin, the previous approved row is still present with
        # is_deleted=False and request_status="approved"; without the
        # status filter the new request would silently no-op and the
        # owner would never see a fresh inbox notification.
        is_already_requested = InboxItems.objects.filter(
            team=data["team"],
            sender=data["sender"],
            receiver=data["receiver"],
            item_type=data["item_type"],
            request_status="pending",
            is_deleted=False,
        ).exists()

        serializer = InboxItemsSerializer(data=data)
        if serializer.is_valid():
            if is_already_requested == False:
                item = serializer.save()
                # Web-push the request recipient (team / project / GM owner).
                from origin.services.webpush_dispatch import schedule_push_for_inbox_item

                schedule_push_for_inbox_item(item)
            return Response(
                {
                    "wsType": "inbox",
                    "alreadyExist": is_already_requested,
                    "data": {
                        "itemId": serializer.data.get("item_id", None),
                        "itemBody": serializer.data.get("item_body", None),
                        "itemType": serializer.data.get("item_type", None),
                        "isRead": serializer.data.get("is_read", None),
                        "tsSent": serializer.data.get("ts_created_at", None),
                        **echo_sender_keys(request.user, serializer.data.get("receiver")),
                    },
                    "receiver": serializer.data.get("receiver", None),
                    **block_effects.quiet_mark(request, InboxItems(**serializer.validated_data)),
                },
                status=status.HTTP_201_CREATED,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)


class InboxItemForJoinProjectRequestView(AuthenticatedAPIView):
    def post(self, request):
        body = body_object(request)
        if res := _require_team(request, body.get("team_id")):
            return res
        # The project is named inside `item_optionals`, so that has to be an object with a
        # `project_id` before the lookup (a string or a list there was a TypeError, a missing
        # key a KeyError: both 500). A project id that is not a number names no project.
        if res := require_fields(body, objects=("item_optionals",)):
            return res
        if res := require_fields(
            body["item_optionals"], "project_id", message="item_optionals.project_id is required."
        ):
            return res
        project_id = as_int(body["item_optionals"]["project_id"])
        project_owner_id = []
        if project_id is not None:
            project_owner_id = list(
                ProjectMaster.objects.filter(team_id=body["team_id"], project_id=project_id)
                # A hidden project does not take join requests from outsiders (MIP-1699).
                .filter(visible_projects_q(request.user.id))
                .exclude(owner__isnull=True)
                .values_list("owner", flat=True)
            )
        if not project_owner_id:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if res := require_fields(body, "item_body"):
            return res

        data = {
            "team": body["team_id"],
            "sender": request.user.id,
            "receiver": project_owner_id[0],  # Send to the project owner
            "item_body": body["item_body"],
            "item_type": 2,  # Always: the approval refuses anything else
            "item_optionals": body["item_optionals"],
            "is_read": False,
        }

        # Only block on outstanding (pending) requests. See the team
        # equivalent above for the leave-then-rejoin rationale.
        is_already_requested = InboxItems.objects.filter(
            team=data["team"],
            sender=data["sender"],
            receiver=data["receiver"],
            item_type=data["item_type"],
            item_optionals=data["item_optionals"],
            request_status="pending",
            is_deleted=False,
        ).exists()

        serializer = InboxItemsSerializer(data=data)
        if serializer.is_valid():
            if is_already_requested == False:
                item = serializer.save()
                # Web-push the request recipient (team / project / GM owner).
                from origin.services.webpush_dispatch import schedule_push_for_inbox_item

                schedule_push_for_inbox_item(item)
            return Response(
                {
                    "wsType": "inbox",
                    "alreadyExist": is_already_requested,
                    "data": {
                        "itemId": serializer.data.get("item_id", None),
                        "itemBody": serializer.data.get("item_body", None),
                        "itemType": serializer.data.get("item_type", None),
                        "isRead": serializer.data.get("is_read", None),
                        "tsSent": serializer.data.get("ts_created_at", None),
                        **echo_sender_keys(request.user, serializer.data.get("receiver")),
                    },
                    "receiver": serializer.data.get("receiver", None),
                    **block_effects.quiet_mark(request, InboxItems(**serializer.validated_data)),
                },
                status=status.HTTP_201_CREATED,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)


def _gm_channel_by_uuid(gm_id):
    """Resolve a v3 GM `Channel` by its UUID.

    The GM-join flow carries the v3 channel UUID as `gm_id`: v3 GMs are
    created natively and have no legacy chat id, so the old
    `resolve_channel(2, <legacy int>)` bridge can never find them.
    Returns the GM Channel, or None on a miss / malformed id / non-GM.
    """
    if not gm_id:
        return None
    try:
        return Channel.objects.filter(id=gm_id, kind=ChannelKind.GM, is_deleted=False).first()
    except (ValueError, ValidationError):
        return None


def _may_join_group(channel, user_id) -> bool:
    """May this person be in this group chat: by their own place in its team, or by a share of
    this very chat."""
    return belongs_without_a_share(channel.team_id, user_id) or (
        grant_admitting(ExternalGrant.ObjectType.CHANNEL, channel.id, user_id) is not None
    )


def _requester_still_in_team(item, team_id, *, allow_guest: bool) -> bool:
    """Is the request's sender still a member (or, with `allow_guest`, a guest) of `team_id`?
    When not, the request is closed here (rejected, read) and False is returned: a departure
    withdraws pending requests (`member_removal.withdraw_join_requests`), and this covers one
    still pending from before that or by any path that missed it (MIP-2831)."""
    sender = item.sender_id
    if is_team_member(team_id, sender) or (allow_guest and is_guest(team_id, sender)):
        return True
    _close_unadmitted(item)
    return False


def _close_unadmitted(item) -> None:
    """Close a pending request whose sender may no longer be let in."""
    update_inbox_rows(
        InboxItems.objects.filter(item_id=item.item_id, request_status=REQUEST_PENDING),
        request_status="rejected",
        is_read=True,
    )


class JoinGMFromInboxView(AuthenticatedAPIView):
    """POST /api/v2/gm/join/fromInbox/ — approve a GM-join request.

    Replaces the legacy `gm/join/fromInbox/` route deleted in the v3
    cutover. The inbox item (item_type=3) carries the requester in
    `sender` and the target GM's v3 channel UUID + display name in
    `item_optionals.gm_id` / `gm_name`. Resolves the GM by UUID, verifies
    the approver (request.user) is a member of that GM (404 otherwise — no
    existence leak), then idempotently adds the requester as a
    `ChannelMember`. Returns the camelCase shape the Flask
    `approve_join_gm_request` handler expects: `{attendee, gmName, gmId}`.
    """

    def post(self, request):
        # A real GM-join request (MIP-1014): it used to be any inbox item by
        # id, of any type and in any state, and a missing or non-numeric
        # `item_id` was a 500.
        item, error = load_approvable_item(request, item_type=JOIN_GM_REQUEST)
        if error is not None:
            return error
        sender_id = item.sender_id

        optionals = item.item_optionals if isinstance(item.item_optionals, dict) else {}
        gm_id = optionals.get("gm_id")
        gm_name = optionals.get("gm_name")

        gm_channel = _gm_channel_by_uuid(gm_id)
        if gm_channel is None:
            return Response(
                {"error": "GM channel not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        # The approver must be the GM owner or an active member (the
        # raw `ChannelMember` row IS a group chat's membership; `_gm_channel_by_uuid` only
        # resolves a GM, so a project chat's mirror rows never reach this: MIP-1523).
        # request is delivered to the GM owner; the owner-id check also
        # covers any GM whose owner lacks an explicit member row). 404 —
        # don't leak existence.
        # The owner counts only while still on the chat's team (MIP-2829): a departure keeps
        # nothing else of theirs here, and a kept owner FK let a removed owner admit people.
        is_authorized = (
            str(gm_channel.owner_id) == str(request.user.id)
            and is_team_member(gm_channel.team_id, request.user.id)
        ) or (
            ChannelMember.objects.filter(
                channel=gm_channel, user=request.user, is_deleted=False
            ).exists()
        )
        if not is_authorized:
            return Response(
                {"error": "GM channel not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        # A View only participant of a shared chat admits nobody into it (MIP-2571).
        if res := view_only_channel_response(gm_channel, request.user.id):
            return res
        approved = {"attendee": str(sender_id), "gmName": gm_name, "gmId": str(gm_id)}
        membership = ChannelMember.objects.filter(
            channel=gm_channel, user_id=sender_id, is_deleted=False
        )
        if not is_still_open(item):
            return refuse_or_repeat(item, request.user, approved, still_granted=membership.exists)
        # The requester must still be someone who may ask (MIP-2831): the rule the request was
        # filed under (`_require_team`, a member or a guest of the team). Someone who has left
        # since is refused, and their request closes.
        if not _requester_still_in_team(item, gm_channel.team_id, allow_guest=True):
            return already_answered()

        # Idempotent: re-activate a soft-deleted membership rather than
        # duplicating (mirrors ChannelMembersView.post).
        with transaction.atomic():
            # The chat's shares before the request row (the lock order in
            # `services/external_grants`), so none can end between this check and the write.
            lock_shares(active_grants_for_object(ExternalGrant.ObjectType.CHANNEL, gm_channel.id))
            row = locked(item)
            if not is_still_open(row):
                return refuse_or_repeat(
                    row, request.user, approved, still_granted=membership.exists
                )
            if not _may_join_group(gm_channel, sender_id):
                _close_unadmitted(item)
                return already_answered()
            ChannelMember.objects.update_or_create(
                channel=gm_channel,
                user_id=sender_id,
                defaults={"is_deleted": False, "role": "member"},
            )
            from origin.services import group_links

            group_links.mark_by_hand("channel", gm_channel.id, sender_id)
            # Settle the consumed request so it stops showing as pending in
            # the approver's inbox (previously never flipped).
            mark_approved(item)
            tell_approved(
                item,
                request.user,
                gm_name or "a group chat",
                {"gm_id": str(gm_id), "gm_name": gm_name},
            )

        # A push that names the chat, besides the notice's own.
        from origin.services.webpush_dispatch import schedule_push_to_user

        schedule_push_to_user(
            recipient_id=sender_id,
            category="inbox",
            title=f"Your request to join {gm_name or 'a group chat'} was approved",
            url="/workspace/inbox",
            actor=request.user,
            team_id=gm_channel.team_id,
        )

        return Response({**approved, "noticeSent": True}, status=status.HTTP_201_CREATED)


class InboxItemForJoinGMRequestView(AuthenticatedAPIView):
    def post(self, request):
        body = body_object(request)
        if res := _require_team(request, body.get("team_id")):
            return res
        # `item_optionals` has to be an object with a `gm_id` before the lookup (see the
        # project request above for why).
        if res := require_fields(body, objects=("item_optionals",)):
            return res
        if res := require_fields(
            body["item_optionals"], "gm_id", message="item_optionals.gm_id is required."
        ):
            return res
        # Resolve the GM's owner via its v3 channel. The FE sends the v3
        # channel UUID as `gm_id` (v3 GMs have no legacy chat id);
        # `Channel.owner` is the GM owner who should receive the request.
        gm_channel = _gm_channel_by_uuid(body["item_optionals"]["gm_id"])
        # A GM of the team the request is filed in: the caller was checked against `team_id`
        # above, not against the GM's team, so a member of one team could address a request to
        # the owner of a GM in another, and have themselves added there on Approve.
        # A group with no live owner (none, or a deleted account) addresses the request to its
        # longest-standing host-side member instead (MIP-1550); with nobody to receive it, 404.
        gm_owner_id = join_request_receiver(gm_channel) if gm_channel is not None else None
        if (
            gm_channel is None
            or not gm_owner_id
            or gm_channel.team_id != as_uuid(body["team_id"])
            # A hidden group does not take join requests from outsiders (MIP-1699).
            or channel_hidden_from(gm_channel, request.user.id)
            or not _may_join_group(gm_channel, request.user.id)
        ):
            return Response(
                {"error": "GM not found or has no owner."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if res := require_fields(body, "item_body"):
            return res

        data = {
            "team": body["team_id"],
            "sender": request.user.id,
            "receiver": gm_owner_id,  # Send to the gm owner
            "item_body": body["item_body"],
            # Always: the approval refuses anything else. This used to be
            # `body["item_type"]`, so a caller could file an item of ANY type
            # (a team-ownership claim with a deadline already past, a Genos
            # digest, a project request naming someone else's project)
            # addressed to the GM owner. An `item_type` in the body is ignored.
            "item_type": JOIN_GM_REQUEST,
            # The GM's own name where one was sent: the approval shows it in its push and its
            # answer, and what the requester typed there is text the approver is asked to trust.
            "item_optionals": {
                **body["item_optionals"],
                **({"gm_name": gm_channel.title} if "gm_name" in body["item_optionals"] else {}),
            },
            "is_read": False,
        }

        # Only block on outstanding (pending) requests. See the team
        # equivalent above for the leave-then-rejoin rationale.
        is_already_requested = InboxItems.objects.filter(
            team=data["team"],
            sender=data["sender"],
            receiver=data["receiver"],
            item_type=data["item_type"],
            item_optionals=data["item_optionals"],
            request_status="pending",
            is_deleted=False,
        ).exists()

        serializer = InboxItemsSerializer(data=data)
        if serializer.is_valid():
            if is_already_requested == False:
                item = serializer.save()
                # Web-push the request recipient (team / project / GM owner).
                from origin.services.webpush_dispatch import schedule_push_for_inbox_item

                schedule_push_for_inbox_item(item)
            return Response(
                {
                    "wsType": "inbox",
                    "alreadyExist": is_already_requested,
                    "data": {
                        "itemId": serializer.data.get("item_id", None),
                        "itemBody": serializer.data.get("item_body", None),
                        "itemType": serializer.data.get("item_type", None),
                        "isRead": serializer.data.get("is_read", None),
                        "tsSent": serializer.data.get("ts_created_at", None),
                        **echo_sender_keys(request.user, serializer.data.get("receiver")),
                    },
                    "receiver": serializer.data.get("receiver", None),
                    **block_effects.quiet_mark(request, InboxItems(**serializer.validated_data)),
                },
                status=status.HTTP_201_CREATED,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)


#############################
# Note access request views
#############################


# Note-type ints match origin.views.utils.note_role (1=personal, 2=task,
# 3=chat). Kept as a local map so the request/grant pair below can
# resolve the right master table without importing the note views.
def _note_master_for_type(note_type):
    from origin.models.note.chat_note_models import ChatNoteMaster
    from origin.models.note.personal_note_models import PersonalNoteMaster
    from origin.models.note.task_note_models import TaskNoteMaster

    return {1: PersonalNoteMaster, 2: TaskNoteMaster, 3: ChatNoteMaster}.get(note_type)


def _note_and_owner(note_type, note_id):
    """Resolve (note, owner_user_id) for one note, or (None, None).

    The owner is the explicit `NotePermissionMaster` ROLE_OWNER row when
    one exists (the canonical "note owner" the role-management UI shows),
    falling back to the master row's `owner` FK for notes created before
    the permission table was backfilled. The FK owner of a TASK note counts only while they are on
    its project (MIP-1511), and of a CHAT note only while the one chat-note rule still gives them a
    role (MIP-1551, `get_effective_role`): one who left is nobody to ask, and cannot approve a
    request.
    """
    from origin.models.note.common_note_models import NotePermissionMaster
    from origin.views.utils.note_role import ROLE_OWNER, get_effective_role

    model = _note_master_for_type(note_type)
    if model is None:
        return None, None
    note = model.objects.filter(note_id=note_id).first()
    if note is None:
        return None, None
    owner_id = (
        NotePermissionMaster.objects.filter(
            note_type=note_type, note_id=note_id, role_id=ROLE_OWNER
        )
        .values_list("user_id", flat=True)
        .first()
    )
    if owner_id:
        return note, owner_id
    fallback = getattr(note, "owner_id", None)
    if note_type == 2 and fallback is not None:
        from origin.models.project.prj_models import ProjectMembers

        if not ProjectMembers.objects.filter(
            project_id=note.project_id, attendee_id=fallback
        ).exists():
            fallback = None
    elif note_type == 1 and fallback is not None:
        # A personal / Team Notes note's author answers only while still on its team (MIP-2829):
        # their grant rows went with the departure, and approving writes a folder-wide grant.
        if not is_team_member(note.team_id, fallback):
            fallback = None
    elif note_type == 3 and fallback is not None:
        # The one rule (an explicit row, else `chat_note_member_q`), not `owner_id` alone.
        if get_effective_role(fallback, note_type, note_id) is None:
            fallback = None
    return note, fallback


class InboxItemForNoteAccessRequestView(AuthenticatedAPIView):
    """POST /api/v2/inbox/noteAccessRequest/ — file a note-access request.

    Body: {team_id, note_type, note_id}. The sender is ALWAYS the
    authenticated caller (never a body field), and the note title is
    resolved server-side — a role-less requester can't read the note, so
    the client doesn't (and must not need to) know its title. Mirrors
    `InboxItemForJoinProjectRequestView`: resolves the note owner as the
    receiver, dedupes pending requests, web-pushes the owner.
    """

    def post(self, request):
        team_id = request.data.get("team_id")
        try:
            note_type = int(request.data.get("note_type"))
            note_id = int(request.data.get("note_id"))
        except (TypeError, ValueError):
            return Response(
                {"error": "note_type and note_id must be integers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        from origin.views.utils.note_role import get_effective_role
        from origin.views.utils.scope_guards import is_team_member

        # The caller must belong to the team the request names, or a stranger who knows a team id
        # could tell a note that exists from one that does not (the request would be filed and
        # the note's title handed back). The answer is the one a missing note gets.
        if not is_team_member(team_id, request.user.id):
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)

        note, owner_id = _note_and_owner(note_type, note_id)
        if note is None or owner_id is None:
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
        if str(getattr(note, "team_id", "") or "") != str(team_id):
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)

        # Someone with any effective role doesn't need to request access.
        if get_effective_role(request.user.id, note_type, note_id, team_id) is not None:
            return Response(
                {"error": "You already have access to this note."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        sender = request.user
        note_title = note.title or "Untitled note"
        item_body = [
            {
                "type": "paragraph",
                "props": {
                    "textColor": "default",
                    "textAlignment": "left",
                    "backgroundColor": "default",
                },
                "content": [
                    {
                        "type": "mention",
                        "props": {
                            "teamId": str(team_id),
                            "userId": str(sender.id),
                            "teamName": "N/A",
                            "userName": sender.username or "",
                            "userEmail": sender.email or "",
                            "avatarImgPath": "",
                            "tsLastSeen": "",
                            "tsJoined": "",
                            "customStatus": "",
                        },
                    },
                    {"text": " is requesting access to the note - ", "type": "text", "styles": {}},
                    {
                        "text": note_title,
                        "type": "text",
                        "styles": {"bold": True, "textColor": "pink"},
                    },
                    {"text": ".", "type": "text", "styles": {}},
                ],
                "children": [],
            },
            {
                "type": "paragraph",
                "props": {
                    "textColor": "default",
                    "textAlignment": "left",
                    "backgroundColor": "default",
                },
                "content": [
                    {"text": "Waiting for your approval...", "type": "text", "styles": {}},
                ],
                "children": [],
            },
        ]

        data = {
            "team": team_id,
            "sender": sender.id,
            "receiver": owner_id,
            "item_body": item_body,
            "item_type": 4,
            "item_optionals": {
                "note_type": note_type,
                "note_id": note_id,
                "note_title": note_title,
            },
            "is_read": False,
        }

        # Only block on outstanding (pending) requests — a rejected or
        # revoked-then-re-requested flow stays possible (same rationale
        # as the team/project variants above).
        is_already_requested = InboxItems.objects.filter(
            team=data["team"],
            sender=data["sender"],
            receiver=data["receiver"],
            item_type=data["item_type"],
            item_optionals=data["item_optionals"],
            request_status="pending",
            is_deleted=False,
        ).exists()

        serializer = InboxItemsSerializer(data=data)
        if serializer.is_valid():
            if is_already_requested == False:  # noqa: E712 — house style in this module
                item = serializer.save()
                from origin.services.webpush_dispatch import schedule_push_for_inbox_item

                schedule_push_for_inbox_item(item)
            return Response(
                {
                    "wsType": "inbox",
                    "alreadyExist": is_already_requested,
                    "data": {
                        "itemId": serializer.data.get("item_id", None),
                        "itemBody": serializer.data.get("item_body", None),
                        "itemType": serializer.data.get("item_type", None),
                        "isRead": serializer.data.get("is_read", None),
                        "tsSent": serializer.data.get("ts_created_at", None),
                        **echo_sender_keys(sender, serializer.data.get("receiver")),
                        # Carried so the owner's live-delivered item is
                        # note-clickable without waiting for a reload — mirrors
                        # the field the delta GET now returns.
                        "itemOptionals": serializer.data.get("item_optionals", None),
                    },
                    "receiver": serializer.data.get("receiver", None),
                    "noteTitle": note_title,
                    **block_effects.quiet_mark(request, InboxItems(**serializer.validated_data)),
                },
                status=status.HTTP_201_CREATED,
            )

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)


class GrantNoteAccessFromInboxView(AuthenticatedAPIView):
    """POST /api/v2/note/role/fromInbox/ — approve a note-access request.

    The inbox item (item_type=4) carries the requester in `sender` and
    the target note in `item_optionals`. The approver (request.user)
    must be the note's owner (404 otherwise — no existence leak).
    Grants VIEWER via `NotePermissionMaster` unless the requester
    already has an explicit role (never downgrades), settles the
    request, and web-pushes the requester. Returns the camelCase shape
    the Flask `approve_note_access_request` handler forwards.
    """

    def post(self, request):
        # A real note-access request (MIP-1014): see `JoinGMFromInboxView`.
        item, error = load_approvable_item(request, item_type=NOTE_ACCESS_REQUEST)
        if error is not None:
            return error
        sender_id = item.sender_id

        optionals = item.item_optionals if isinstance(item.item_optionals, dict) else {}
        try:
            note_type = int(optionals.get("note_type"))
            note_id = int(optionals.get("note_id"))
        except (TypeError, ValueError):
            return Response(
                {"error": "Inbox item carries no note reference."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        note, owner_id = _note_and_owner(note_type, note_id)
        if note is None or owner_id is None or str(owner_id) != str(request.user.id):
            # Missing note OR non-owner approver — 404 either way so we
            # don't leak whether the note exists.
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
        # As `note_sharing`: a View only participant changes nobody's access (MIP-2571).
        if res := view_only_note_response(note_type, note_id, request.user.id):
            return res
        note_title = optionals.get("note_title") or note.title or "Untitled note"
        approved = {
            "attendee": str(sender_id),
            "noteTitle": note_title,
            "noteType": note_type,
            "noteId": note_id,
        }

        def still_granted() -> bool:
            return get_effective_role(sender_id, note_type, note_id) is not None

        if not is_still_open(item):
            return refuse_or_repeat(item, request.user, approved, still_granted=still_granted)
        # Note access is asked by a team member only (`InboxItemForNoteAccessRequestView`); one who
        # has left since gets nothing (MIP-2831).
        if not _requester_still_in_team(item, note.team_id or item.team_id, allow_guest=False):
            return already_answered()

        from origin.models.note.common_note_models import (
            NoteFolderPermission,
            NotePermissionMaster,
        )
        from origin.views.utils.mention_membership import is_team_folder
        from origin.views.utils.note_folder_role import effective_folder_id

        # For a note in a TEAM folder, the folder is the ACL carrier —
        # approval must land there, as a folder Viewer role. A per-note
        # NotePermissionMaster row (the old behavior) produced an access
        # shape the entire Team Notes UI is blind to: the requester could
        # open the note, but the folder's members dialog didn't list
        # them, the Team Notes sidebar showed them nothing (both read
        # folder grants), and the note opened under the My/Shared bucket.
        folder_id = effective_folder_id(note.note_id) if note_type == 1 else None
        team_folder_id = folder_id if is_team_folder(folder_id) else None
        with transaction.atomic():
            row = locked(item)
            if not is_still_open(row):
                return refuse_or_repeat(row, request.user, approved, still_granted=still_granted)
            if team_folder_id is not None:
                # get_or_create, not update_or_create: never downgrade a
                # role the folder already grants (e.g. promoted to
                # Editor between request and approval).
                NoteFolderPermission.objects.get_or_create(
                    folder_id=team_folder_id,
                    user_id=sender_id,
                    defaults={
                        "team_id": note.team_id,
                        "role_id": ROLE_VIEWER,
                        "granted_by_id": request.user.id,
                    },
                )
            # Never downgrade an existing explicit role (e.g. the owner
            # granted Editor between request and approval).
            elif get_explicit_role(sender_id, note_type, note_id) is None:
                NotePermissionMaster.objects.create(
                    team_id=note.team_id,
                    user_id=sender_id,
                    note_type=note_type,
                    note_id=note_id,
                    role_id=ROLE_VIEWER,
                )
            mark_approved(item)
            tell_approved(item, request.user, note_title)

        from origin.services.webpush_dispatch import schedule_push_to_user

        schedule_push_to_user(
            recipient_id=sender_id,
            category="inbox",
            title=f"Your request to access {note_title} was approved",
            url="/workspace/inbox",
            actor=request.user,
            team_id=note.team_id,
        )

        return Response({**approved, "noticeSent": True}, status=status.HTTP_201_CREATED)
