import logging

from django.db import transaction
from django.db.models import Case, CharField, F, IntegerField, Q, Value, When
from rest_framework import status
from rest_framework.response import Response

from apis.request_id import describe_exception, error_response
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.user_models import CustomUser
from origin.search_engine.quota import NOTE_CREATE_KEY, increment_usage
from origin.serializers.note.note_serializers import *
from origin.services.archive import archived_channel_response, archived_chat_note_response
from origin.services.channel_scope import (
    chat_member_q,
    chat_note_member_q,
    team_direct_chat_ids,
)
from origin.services.chat_note_access import rederive_on_move
from origin.services.note_delete import DeleteRefused, delete_note
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.chat_note_target import (
    ChatNoteTargetNotFound,
    chat_note_roles,
    resolve_chat_note_target,
)
from origin.views.utils.forged_fields import refuse_forged_fields, stored_values
from origin.views.utils.html_note_refusal import html_note_put_refusal
from origin.views.utils.mention_handler import (
    extractMentionedUsers,
    mention_delta_for_viewer,
    mention_ids_filter,
    mentions_in_tables,
    resolve_mentions,
)
from origin.views.utils.mention_membership import non_member_mentions
from origin.views.utils.note_role import (
    ROLE_EDITOR,
    get_effective_role,
    readable_note_ids,
    require_read_role,
    require_write_role,
)
from origin.views.utils.note_version import (
    snapshot_note_version,
    ts_edited,
)
from origin.views.utils.quota_guards import check_monthly_creation_quota
from origin.views.utils.request_validators import (
    as_int,
    validate_request_data,
    validate_request_user,
)
from origin.views.utils.scope_guards import require_team_participant_or_response
from origin.views.utils.upload_validation import check_attachment_upload

logger = logging.getLogger(__name__)

NOTE_TYPE = 3  # Chat Notes

# Columns of a note that its autosave PUT never changes (MIP-1018).
CHAT_NOTE_SERVER_OWNED_FIELDS = (
    "team",
    "owner",
    "chat_type",
    "channel",
    "is_thread",
    "thread_root_id",
    "parent_note_id",
    "mentioned_user_ids",
)


def _chat_membership_filters(team_id, user_id):
    """A Q matching the chat notes the user has implicit access to in this team.

    The rule is `channel_scope.chat_note_member_q` (MIP-1474), the one `get_effective_role`
    answers a single note with: a project chat is read by the people on the project (its
    channel-member row only mirrors it), any other chat by its live members. Narrowed to the
    chats this team lists: its own channels, and the direct chats whose two people are both on
    it (`team_direct_chat_ids`). The sidebar must not list a note the person is then refused on
    opening.
    """
    listed = Q(channel__team_id=team_id) | Q(channel_id__in=team_direct_chat_ids(team_id, user_id))
    return chat_note_member_q(user_id) & listed


def _accessible_chat_note_ids(team_id, user_id):
    """Notes the user can see: chat-member notes + explicitly granted notes."""
    membership_q = _chat_membership_filters(team_id, user_id)
    if membership_q:
        member_note_ids = set(
            ChatNoteMaster.objects.filter(team=team_id)
            .filter(membership_q)
            .values_list("note_id", flat=True)
        )
    else:
        member_note_ids = set()

    explicit_note_ids = set(
        NotePermissionMaster.objects.filter(
            team=team_id, user=user_id, note_type=NOTE_TYPE
        ).values_list("note_id", flat=True)
    )
    return member_note_ids | explicit_note_ids


def _role_map(user_id, note_ids):
    """Map note_id -> role_id from explicit NotePermissionMaster rows."""
    return {
        row["note_id"]: row["role_id"]
        for row in NotePermissionMaster.objects.filter(
            user=user_id, note_type=NOTE_TYPE, note_id__in=list(note_ids)
        ).values("note_id", "role_id")
    }


class AllChatNotesView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        accessible = _accessible_chat_note_ids(data["team_id"], request_user_id)
        role_map = _role_map(request_user_id, accessible)

        notes = list(
            ChatNoteMaster.objects.filter(team=data["team_id"], note_id__in=accessible)
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                chatType=F("chat_type"),
                chatId=F("channel_id"),
                isThread=F("is_thread"),
                threadId=F("thread_root_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
            )
            .order_by("-tsUpdated")
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "noteId",
                "parentNoteId",
                "chatType",
                "chatId",
                "isThread",
                "threadId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "bodyFormat",
            )
        )

        for n in notes:
            n["roleId"] = role_map.get(n["noteId"], ROLE_EDITOR)

        return Response(notes, status=status.HTTP_200_OK)


class AllChatNoteMetaView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        accessible = _accessible_chat_note_ids(data["team_id"], request_user_id)

        chat_notes = (
            ChatNoteMaster.objects.filter(team=data["team_id"], note_id__in=accessible)
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                chatType=F("chat_type"),
                chatId=F("channel_id"),
                isThread=F("is_thread"),
                threadId=F("thread_root_id"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
                chatTypeName=Case(
                    When(chat_type=1, then=Value("DM")),
                    When(chat_type=2, then=Value("GM")),
                    When(chat_type=3, then=Value("PM")),
                    When(chat_type=4, then=Value("DM")),
                    default=Value("Chat"),
                    output_field=CharField(),
                ),
            )
            .order_by("-tsUpdated")
            .values(
                "noteType",
                "noteId",
                "parentNoteId",
                "chatType",
                "chatTypeName",
                "chatId",
                "isThread",
                "threadId",
                "title",
                "tsUpdated",
                "bodyFormat",
            )
        )

        # Convert to list and add chat names based on chat type
        notes_list = list(chat_notes)

        # `note["chatId"]` is now the v3 `Channel` UUID for every kind, so
        # all four name maps are keyed directly by channel UUID. No legacy
        # `legacy_chat_id` indirection — the channel id IS the key.
        dm_ids = [n["chatId"] for n in notes_list if n["chatType"] == 1]
        gm_ids = [n["chatId"] for n in notes_list if n["chatType"] == 2]
        pm_ids = [n["chatId"] for n in notes_list if n["chatType"] == 3]
        mdm_ids = [n["chatId"] for n in notes_list if n["chatType"] == 4]

        # Resolve chat display names off the v3 unified schema, keyed by
        # `Channel.id`: DM partner from `ChannelMember`; GM/MDM from
        # `Channel.title`; PM from the channel's `project__project_name`.
        dm_partner_names = {}
        gm_names = {}
        mdm_names = {}

        # GM + MDM display names from Channel.title, keyed by Channel.id.
        if gm_ids or mdm_ids:
            for ch in Channel.objects.filter(
                id__in=(gm_ids + mdm_ids),
                kind__in=[ChannelKind.GM, ChannelKind.MDM],
                is_deleted=False,
            ).values("id", "kind", "title"):
                if ch["kind"] == ChannelKind.GM:
                    gm_names[ch["id"]] = ch["title"]
                else:
                    mdm_names[ch["id"]] = ch["title"]

        # DM partner usernames: the *other* member of each DM channel,
        # keyed by Channel.id. `dm_ids` are chatType 1 notes, a direct message, whose
        # membership IS its `ChannelMember` row, and this only names a partner (it opens
        # nothing), so it does not go through `chat_member_q` (MIP-1523).
        if dm_ids:
            members_by_chan: dict = {}
            for m in ChannelMember.objects.filter(channel_id__in=dm_ids, is_deleted=False).values(
                "channel_id", "user_id"
            ):
                members_by_chan.setdefault(m["channel_id"], []).append(m["user_id"])

            partner_by_chan = {}
            partner_user_ids = set()
            for chan_id, uids in members_by_chan.items():
                partner = next(
                    (u for u in uids if str(u) != str(request_user_id)),
                    uids[0] if uids else None,
                )
                if partner:
                    partner_by_chan[chan_id] = partner
                    partner_user_ids.add(partner)

            user_id_to_name = {
                str(u["id"]): u["username"]
                for u in CustomUser.objects.filter(id__in=partner_user_ids).values("id", "username")
            }
            for chan_id, partner_id in partner_by_chan.items():
                dm_partner_names[chan_id] = user_id_to_name.get(str(partner_id), "Direct Message")

        # PM project names resolved THROUGH the PM channel's project FK
        # (pm_ids are channel UUIDs, not project ids).
        project_names = {}
        if pm_ids:
            project_names = dict(
                Channel.objects.filter(
                    id__in=pm_ids, kind=ChannelKind.PM, is_deleted=False
                ).values_list("id", "project__project_name")
            )

        # Add chat names to notes
        for note in notes_list:
            if note["chatType"] == 1:
                note["chatName"] = dm_partner_names.get(note["chatId"], "Direct Message")
            elif note["chatType"] == 2:
                note["chatName"] = gm_names.get(note["chatId"], f"Group {note['chatId']}")
            elif note["chatType"] == 3:
                note["chatName"] = project_names.get(note["chatId"], f"Project {note['chatId']}")
            elif note["chatType"] == 4:
                note["chatName"] = mdm_names.get(note["chatId"], f"DM {note['chatId']}")
            else:
                note["chatName"] = f"Chat {note['chatId']}"

        return Response(notes_list, status=status.HTTP_200_OK)


class ChatNoteMasterView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "owner": request.GET.get("user_id"),
            "chat_type": request.GET.get("chat_type"),
            "chat_id": request.GET.get("chat_id"),
            "is_thread": request.GET.get("is_thread"),
            "thread_id": request.GET.get("thread_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["owner"])):
            return res

        # `chat_id` is the v3 `Channel` UUID; `thread_id` is the thread-root
        # `Message` UUID. The FE sends `is_thread` as the literal string
        # "True"/"False" in the querystring, so coerce it explicitly —
        # Python's `bool("False")` is True. Only filter `thread_root_id`
        # against the UUID on the thread branch; non-thread notes match
        # `thread_root_id IS NULL` (never filter a UUIDField against
        # "0"/"False"/"null").
        is_thread_bool = str(data["is_thread"]).lower() in ("true", "1")

        chat_notes = ChatNoteMaster.objects.filter(
            team=data["team"],
            owner=data["owner"],
            chat_type=data["chat_type"],
            channel_id=data["chat_id"],
            is_thread=is_thread_bool,
        )
        if is_thread_bool:
            chat_notes = chat_notes.filter(thread_root_id=data["thread_id"])
        else:
            chat_notes = chat_notes.filter(thread_root_id__isnull=True)

        # The caller's OWN notes of this chat, narrowed by the ONE chat-note rule: an author is
        # no exception (MIP-1492), so one whose row was ended when they left, or who is off the
        # project, no longer gets the note back from here. An explicit row still opens it, and a
        # soft-deleted chat's note stays for its row holders (MIP-1505): `readable_note_ids` is
        # the batch form of `get_effective_role`, a fixed number of queries (MIP-1547).
        chat_notes = chat_notes.filter(
            note_id__in=readable_note_ids(
                request_user_id, NOTE_TYPE, chat_notes.values_list("note_id", flat=True)
            )
        )

        chat_notes = (
            chat_notes.annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                chatType=F("chat_type"),
                chatId=F("channel_id"),
                isThread=F("is_thread"),
                threadId=F("thread_root_id"),
                parentNoteId=F("parent_note_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                tsEdited=ts_edited(NOTE_TYPE),
                bodyFormat=F("body_format"),
            )
            .order_by("tsCreated")  # ASC by created at
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "noteId",
                "parentNoteId",
                "chatType",
                "chatId",
                "isThread",
                "threadId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "tsEdited",
                "bodyFormat",
            )
        )

        return Response(list(chat_notes), status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        request_user_id = request.user.id

        # `chat_id` (request) is the v3 `Channel` UUID; DRF's
        # PrimaryKeyRelatedField on the `channel` FK accepts the UUID
        # string. `channel` stays in the validated dict because a missing
        # channel would silently save NULL and create an invisible note.
        data = {
            "team": request.data.get("team_id"),
            "owner": request.data.get("user_id"),
            "channel": request.data.get("chat_id"),
            "title": request.data.get("title"),
            "body": request.data.get("body"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["owner"])):
            return res

        if res := require_team_participant_or_response(request.user, data["team"]):
            return res

        # Assigned AFTER validate_request_data: `is_thread` coerces to a
        # Python bool and `thread_root_id` is None for non-thread notes —
        # validate_request_data 400s on any None value, so these must not
        # be in the validated dict (same pattern as parent_note_id below).
        is_thread_bool = str(request.data.get("is_thread")).lower() in ("true", "1")
        thread_id_raw = request.data.get("thread_id")
        thread_root_id = (
            thread_id_raw
            if (
                is_thread_bool
                and str(thread_id_raw).lower()
                not in ("0", "false", "null", "none", "undefined", "")
            )
            else None
        )

        # The caller must be in the conversation, and the note's kind is
        # the channel's own — the request's `chat_type` is ignored (MIP-838).
        try:
            target = resolve_chat_note_target(
                user_id=request_user_id,
                team_id=data["team"],
                channel_id=data["channel"],
                thread_root_id=thread_root_id,
            )
        except ChatNoteTargetNotFound as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        if res := archived_channel_response(target.channel):
            return res
        data["chat_type"] = target.chat_type

        # Tier quota: monthly note-creation cap (shared across
        # personal / task / chat notes).
        if res := check_monthly_creation_quota(request_user_id, NOTE_CREATE_KEY, "note_create"):
            return res

        data["is_thread"] = is_thread_bool
        data["thread_root_id"] = target.thread_root_id
        data["parent_note_id"] = request.data.get("parent_note_id")
        # A sub-note stays in its parent's conversation.
        if data["parent_note_id"] is not None:
            parent_id = as_int(data["parent_note_id"])
            if (
                not ChatNoteMaster.objects.filter(
                    note_id=parent_id,
                    channel=target.channel,
                    thread_root_id=target.thread_root_id,
                ).exists()
                or get_effective_role(request_user_id, NOTE_TYPE, parent_id) is None
            ):
                return Response(
                    {"error": "Parent note not found."}, status=status.HTTP_400_BAD_REQUEST
                )

        serializer = ChatNoteMasterSerializer(data=data)
        if serializer.is_valid():
            try:
                # Wrap the database operations in a transaction
                with transaction.atomic():
                    # First, create the main note
                    # The serializer's save() method will call its .create() method
                    serializer.save()

                    note = {
                        "teamId": serializer.data["team"],
                        "ownerId": serializer.data["owner"],
                        "noteType": NOTE_TYPE,
                        "noteId": serializer.data["note_id"],
                        "parentNoteId": serializer.data["parent_note_id"],
                        "chatType": serializer.data["chat_type"],
                        "chatId": serializer.data["channel"],
                        "isThread": serializer.data["is_thread"],
                        "threadId": serializer.data["thread_root_id"],
                        "title": serializer.data["title"],
                        "body": serializer.data["body"],
                        "tsCreated": serializer.data["ts_created_at"],
                        "tsUpdated": serializer.data["ts_updated_at"],
                    }

                    # Second, fan out note roles to the chat's members
                    # (see `chat_note_roles` for the matrix by chat kind).
                    team_obj = TeamMaster.objects.get(team_id=data["team"])
                    note_id = note["noteId"]
                    role_by_user = chat_note_roles(
                        channel=target.channel, creator_id=request_user_id
                    )

                    for uid, role_id in role_by_user.items():
                        NotePermissionMaster.objects.update_or_create(
                            user_id=uid,
                            note_type=NOTE_TYPE,
                            note_id=note_id,
                            defaults={"team": team_obj, "role_id": role_id},
                        )

                    # Third, write the initial version snapshot (v1).
                    snapshot_note_version(
                        team=team_obj,
                        editor=request.user,
                        note_type=NOTE_TYPE,
                        note_id=note["noteId"],
                        title=note["title"],
                        body=note["body"],
                    )

            except Exception as e:
                # The cause goes to the log, not to the client (MIP-622).
                return error_response(
                    "chat note create failed", e, message="Failed to create note and role."
                )

            increment_usage(str(request_user_id), NOTE_CREATE_KEY)

            # If the transaction is successful, return the created note data
            return Response(note, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        request_user_id = request.user.id

        data = {
            "note_id": request.data.get("note_id"),
            "title": request.data.get("title"),
        }
        # No `body` key at all: a rename, which leaves the stored body as it is. The app's
        # copy can be older than an agent's write (MIP-2819).
        if "body" in request.data:
            data["body"] = request.data.get("body")

        if res := validate_request_data(data):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note_id"]):
            return res

        if res := archived_chat_note_response(data["note_id"]):
            return res

        try:
            note = ChatNoteMaster.objects.get(note_id=data["note_id"])
        except ChatNoteMaster.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        # An HTML note's text is made from its page (MIP-2218): guide, write nothing.
        if res := html_note_put_refusal(note):
            return res

        # An autosave changes the title and the body, and the app sends nothing
        # else (moves have their own endpoints). The whole request used to reach
        # a partial `__all__` serializer, so a writer could also take the note's
        # `owner`, re-file it, or point it at another team, project or channel,
        # past the move endpoints' checks. The note's own value is accepted and
        # unused; any other is a 400 (MIP-1018).
        if res := refuse_forged_fields(
            request.data, stored_values(note, CHAT_NOTE_SERVER_OWNED_FIELDS)
        ):
            return res
        update_data = {key: data[key] for key in ("title", "body") if key in data}
        previous_body = note.body

        # Same mention-extraction pattern as the other note PUTs.
        newly_mentioned_user_ids = []
        all_mentioned_user_ids = []
        removed_user_ids = []
        if "body" in update_data:
            extract_user_handler = extractMentionedUsers()
            extract_user_handler.extract(update_data["body"])
            full_mentioned = resolve_mentions(
                extract_user_handler.mentioned_user_ids,
                extract_user_handler.mentioned_group_ids,
                team_id=note.team_id,
            )
            update_data["mentioned_user_ids"] = list(full_mentioned)

            prev_set = set(note.mentioned_user_ids or [])
            # Only for what is new: a retraction goes by the stored set alone.
            in_tables = mentions_in_tables(previous_body, team_id=note.team_id)
            newly_mentioned_user_ids = list(full_mentioned - prev_set - in_tables)
            removed_user_ids = list(prev_set - full_mentioned)
            all_mentioned_user_ids = list(full_mentioned)

        serializer = ChatNoteMasterSerializer(note, data=update_data, partial=True)
        if serializer.is_valid():
            serializer.save()
            try:
                snapshot_note_version(
                    team=note.team,
                    editor=request.user,
                    note_type=NOTE_TYPE,
                    note_id=note.note_id,
                    title=note.title,
                    body=note.body,
                )
            except Exception as e:
                logger.warning(
                    "NoteVersion snapshot failed for chat note %s: %s",
                    note.note_id,
                    describe_exception(e),
                )
            # A guest is told only of the people mentioned directly (MIP-2798).
            shown = mention_ids_filter(
                team_id=note.team_id, viewer_id=request.user.id, body=note.body
            )
            newly_mentioned_user_ids, all_mentioned_user_ids, removed_user_ids = (
                mention_delta_for_viewer(
                    team_id=note.team_id,
                    viewer_id=request.user.id,
                    previous_body=previous_body,
                    body=note.body,
                    newly=newly_mentioned_user_ids,
                    current=all_mentioned_user_ids,
                    removed=removed_user_ids,
                )
            )
            return Response(
                {
                    **serializer.data,
                    "mentioned_user_ids": shown(serializer.data["mentioned_user_ids"]),
                    "newly_mentioned_user_ids": newly_mentioned_user_ids,
                    "all_mentioned_user_ids": all_mentioned_user_ids,
                    "removed_user_ids": removed_user_ids,
                    # A chat note is readable by CHANNEL members, so a
                    # mention outside the chat 403s on open.
                    "nonMemberMentions": non_member_mentions(
                        newly_mentioned_user_ids,
                        channel_id=note.channel_id,
                        exclude_user_ids=[request_user_id],
                        actor_id=request_user_id,
                    ),
                },
                status=status.HTTP_200_OK,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "note_id": request.GET.get("note_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note_id"]):
            return res

        if res := archived_chat_note_response(data["note_id"]):
            return res

        try:
            delete_note(team_id=data["team"], family="chat", note_id=data["note_id"])
        except DeleteRefused as refused:
            return Response({"error": refused.message, **refused.extra}, status=refused.status)
        return Response(
            {"message": "Note deleted successfully."},
            status=status.HTTP_204_NO_CONTENT,
        )


class SingleChatNoteView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "note_id": request.GET.get("note_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := require_read_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"]):
            return res

        role = get_effective_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"])

        chat_notes = (
            ChatNoteMaster.objects.filter(
                team=data["team"],
                note_id=data["note_id"],
            )
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                roleId=Value(role, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                chatType=F("chat_type"),
                chatId=F("channel_id"),
                isThread=F("is_thread"),
                threadId=F("thread_root_id"),
                parentNoteId=F("parent_note_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                tsEdited=ts_edited(NOTE_TYPE),
                bodyFormat=F("body_format"),
            )
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "roleId",
                "noteId",
                "parentNoteId",
                "chatType",
                "chatId",
                "isThread",
                "threadId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "tsEdited",
                "bodyFormat",
            )
        )

        if len(chat_notes) == 0:
            return Response(
                {"error": "Note not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(chat_notes[0], status=status.HTTP_200_OK)


class ChatNoteAttachmentView(AuthenticatedAPIView):
    def post(self, request):
        request_user_id = request.user.id

        # ChatNoteAttachmentFact mirrors the chat note's v3 routing
        # (chat_type / channel UUID / is_thread / thread-root UUID)
        # alongside the FK to the note. The frontend sends these from
        # `currentChatNote` (chat_id = channel UUID, thread_id = thread-
        # root Message UUID); we forward them through here with the SAME
        # coercion as the parent-note create so the attachment row is
        # routing-symmetric with its note. `channel` stays in the
        # validated dict; `is_thread`/`thread_root_id` are assigned after
        # validate_request_data (it 400s on any None value).
        data = {
            "note": request.data.get("note_id"),
            "uploader": request.data.get("uploader"),
            "note_attachment_url": request.FILES.get("note_attachment_file"),
            "chat_type": request.data.get("chat_type"),
            "channel": request.data.get("chat_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["uploader"])):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note"]):
            return res

        if res := archived_chat_note_response(data["note"]):
            return res

        upload, res = check_attachment_upload(request.user, data["note_attachment_url"])
        if res:
            return res
        data["note_attachment_url"] = upload.file

        is_thread_bool = str(request.data.get("is_thread")).lower() in ("true", "1")
        thread_id_raw = request.data.get("thread_id")
        data["is_thread"] = is_thread_bool
        data["thread_root_id"] = (
            thread_id_raw
            if (
                is_thread_bool
                and str(thread_id_raw).lower()
                not in ("0", "false", "null", "none", "undefined", "")
            )
            else None
        )

        serializer = ChatNoteAttachmentFactSerializer(data=data)
        if serializer.is_valid():
            serializer.save(size_bytes=upload.size_bytes)
            res = {
                "noteType": NOTE_TYPE,
                "noteId": serializer.data["note"],
                "uploader": serializer.data["uploader"],
                "attachmentId": serializer.data["attachment_id"],
                "noteAttachmentUrl": serializer.data["note_attachment_url"],
                "tsCreated": serializer.data["ts_created_at"],
                "tsUpdated": serializer.data["ts_updated_at"],
                **upload.said(),
            }
            return Response(res, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ChatSubNotesView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "owner": request.GET.get("user_id"),
            "note_id": request.GET.get("note_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["owner"])):
            return res

        # Gate by access to the parent note.
        parent_role = get_effective_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"])
        if parent_role is None:
            return Response(
                {"error": "You do not have access to this note."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # ...and then each CHILD by its own role: a child can sit in another chat than its parent
        # (a row moved before the move endpoint cleared `parent_note_id`), and the parent's role
        # says nothing about it. One batched query, the same answer `get_effective_role` gives a single note
        # (MIP-1483); a child the caller may not read is absent, as if it did not exist.
        children = ChatNoteMaster.objects.filter(team=data["team"], parent_note_id=data["note_id"])
        readable_ids = readable_note_ids(
            request_user_id,
            NOTE_TYPE,
            children.values_list("note_id", flat=True),
        )

        sub_notes = (
            children.filter(note_id__in=readable_ids)
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                chatType=F("chat_type"),
                chatId=F("channel_id"),
                isThread=F("is_thread"),
                threadId=F("thread_root_id"),
                parentNoteId=F("parent_note_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
            )
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "noteId",
                "parentNoteId",
                "chatType",
                "chatId",
                "isThread",
                "threadId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "bodyFormat",
            )
        )

        return Response(list(sub_notes), status=status.HTTP_200_OK)


class ChatNoteMoveView(AuthenticatedAPIView):
    """Re-anchor a chat note (and its whole descendant subtree) to a
    different channel. The sidebar's DnD "drop note onto another chat
    folder" lands here.

    Design notes (mirrors TaskNoteMoveView):
      - Dedicated endpoint — the generic PUT's None-strip contract is
        load-bearing for autosave and has no target validation.
      - Thread anchoring is CLEARED on move (`is_thread=False`,
        `thread_root_id=None`): the old thread-root message lives in the
        old channel, so keeping it would leave a dangling cross-channel
        thread pointer.
      - The cascade `.update()` explicitly bumps `ts_updated_at` so the
        incremental OpenSearch reindex re-ingests every moved note with
        the NEW channel's member ACL.
    """

    def put(self, request):
        from django.utils import timezone

        request_user_id = request.user.id

        data = {
            "team_id": request.data.get("team_id"),
            "user_id": request.data.get("user_id"),
            "note_id": request.data.get("note_id"),
            "chat_type": request.data.get("chat_type"),
            "channel_id": request.data.get("channel_id"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note_id"]):
            return res

        if res := archived_chat_note_response(data["note_id"]):
            return res

        try:
            note = ChatNoteMaster.objects.get(team=data["team_id"], note_id=data["note_id"])
        except ChatNoteMaster.DoesNotExist:
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            target_channel = Channel.objects.get(
                id=data["channel_id"], team_id=data["team_id"], is_deleted=False
            )
        except (Channel.DoesNotExist, ValueError):
            return Response(
                {"error": "Target channel not found."}, status=status.HTTP_404_NOT_FOUND
            )

        # The mover must be an active member of the target channel —
        # is a member of it by the rule of `_chat_membership_filters` (`chat_member_q`: a
        # project chat is the project's people, a stray channel-member row is nobody).
        if not Channel.objects.filter(
            chat_member_q(request_user_id), id=target_channel.id
        ).exists():
            return Response(
                {"error": "You are not a member of the target chat."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if res := archived_channel_response(target_channel):
            return res

        now = timezone.now()
        with transaction.atomic():
            # Read BEFORE the notes are re-filed: the roles the old chat's membership wrote on
            # them are re-derived from the target below (MIP-1482).
            moves = [(note.note_id, note.channel, note.owner_id)]
            note.channel = target_channel
            # the channel's own kind, never the request's: `chat_type` must equal it for the
            # note to open (`chat_note_member_q`), and creating a note already ignores the
            # request's value (MIP-838)
            note.chat_type = target_channel.kind
            note.is_thread = False
            note.thread_root_id = None
            # A parent that is not where the note lands (the chat, outside any thread) is
            # left behind.
            if (
                note.parent_note_id is not None
                and not ChatNoteMaster.objects.filter(
                    note_id=note.parent_note_id, channel=target_channel, thread_root_id=None
                ).exists()
            ):
                note.parent_note_id = None
            note.save(
                update_fields=[
                    "parent_note_id",
                    "channel",
                    "chat_type",
                    "is_thread",
                    "thread_root_id",
                    "ts_updated_at",
                ]
            )

            # Cascade to descendants — see TaskNoteMoveView for why the
            # ts_updated_at bump matters (incremental-reindex ACL).
            visited = {note.note_id}
            frontier = [note.note_id]
            while frontier:
                children = list(
                    ChatNoteMaster.objects.filter(team=data["team_id"], parent_note_id__in=frontier)
                    .exclude(note_id__in=visited)
                    .select_related("channel")
                )
                child_ids = [c.note_id for c in children]
                if not child_ids:
                    break
                moves.extend((c.note_id, c.channel, c.owner_id) for c in children)
                ChatNoteMaster.objects.filter(note_id__in=child_ids).update(
                    channel=target_channel,
                    chat_type=target_channel.kind,
                    is_thread=False,
                    thread_root_id=None,
                    ts_updated_at=now,
                )
                visited.update(child_ids)
                frontier = child_ids

            rederive_on_move(moves=moves, target=target_channel)

        return Response(
            {
                "noteType": NOTE_TYPE,
                "noteId": note.note_id,
                "parentNoteId": note.parent_note_id,
                "chatType": note.chat_type,
                "chatId": str(target_channel.id),
                "isThread": False,
                "threadId": None,
                "title": note.title,
                "tsUpdated": note.ts_updated_at,
            },
            status=status.HTTP_200_OK,
        )
