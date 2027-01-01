import logging

from django.db import transaction
from django.db.models import F, IntegerField, Value
from rest_framework import status
from rest_framework.response import Response

from apis.request_id import describe_exception, error_response
from origin.models.note.personal_note_models import PersonalNoteFolder
from origin.search_engine.quota import NOTE_CREATE_KEY, increment_usage
from origin.serializers.note.note_serializers import *
from origin.services.create_correlation import KIND_NOTE, Taken, create_once
from origin.services.note_delete import DeleteRefused, delete_note
from origin.services.note_spaces import team_space_ids_among
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.forged_fields import refuse_forged_fields, stored_values
from origin.views.utils.html_note_refusal import html_note_put_refusal
from origin.views.utils.mention_handler import (
    extractMentionedUsers,
    mention_delta_for_viewer,
    mention_ids_filter,
    mentions_in_tables,
    resolve_mentions,
)
from origin.views.utils.mention_membership import (
    is_team_folder,
    non_member_mentions,
    reachable_mentions,
)
from origin.views.utils.note_folder_role import effective_folder_id, get_folder_role
from origin.views.utils.note_role import (
    ROLE_EDITOR,
    ROLE_OWNER,
    get_effective_role,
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

NOTE_TYPE = 1  # Personal Notes

# Columns of a note that its autosave PUT never changes (MIP-1018).
PERSONAL_NOTE_SERVER_OWNED_FIELDS = (
    "team",
    "owner",
    "folder_id",
    "parent_note_id",
    "mentioned_user_ids",
)


def _my_notes(team_id, owner_id):
    """The notes that belong in the caller's My Notes sidebar, for both list endpoints."""
    # Notes the caller filed in a TEAM folder belong to the Team Notes space and are served by
    # `/note/team/meta/`; excluding them keeps one note out of two sidebar sections. A sub-note
    # has no folder of its own, so it follows its root (`team_space_ids_among`).
    # A Genos Skill's body note lives in a hidden "skill" folder (MIP-2040): it belongs to the
    # Skills page, never to My Notes, and so does a sub-note anywhere under one (MIP-2191).
    skill_folder_ids = PersonalNoteFolder.objects.filter(
        team=team_id, scope=PersonalNoteFolder.SCOPE_SKILL
    ).values_list("folder_id", flat=True)
    mine = PersonalNoteMaster.objects.filter(team=team_id, owner=owner_id)
    team_space = team_space_ids_among(
        mine.values_list("note_id", "folder_id", "parent_note_id"), team_id
    )
    return (
        mine.exclude(folder_id__in=skill_folder_ids)
        .exclude(note_id__in=PersonalNoteMaster.skill_subtree_ids(owner_id=owner_id))
        .exclude(note_id__in=team_space)
    )


class AllPersonalNotesView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        personal_notes = (
            _my_notes(data["team_id"], data["user_id"])
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                roleId=Value(ROLE_OWNER, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                folderId=F("folder_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
            )
            .order_by("tsUpdated")
            .reverse()
            .values(
                "noteType",
                "teamId",
                "ownerId",
                "roleId",
                "noteId",
                "parentNoteId",
                "folderId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "bodyFormat",
            )
        )

        return Response(list(personal_notes), status=status.HTTP_200_OK)


class AllPersonalNoteMetaView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        personal_notes = (
            _my_notes(data["team_id"], data["user_id"])
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                folderId=F("folder_id"),
                tsCreated=F("ts_created_at"),
                tsUpdated=F("ts_updated_at"),
                bodyFormat=F("body_format"),
            )
            .order_by("tsUpdated")
            .reverse()
            .values(
                "noteType",
                "noteId",
                "parentNoteId",
                "folderId",
                "title",
                "tsCreated",
                "tsUpdated",
                "bodyFormat",
            )
        )

        return Response(list(personal_notes), status=status.HTTP_200_OK)


def _may_nest_under(user_id, parent: dict) -> bool:
    """May `user_id` add a sub-note under `parent`? Reading it is enough; so is being the owner
    of a note of their own My Notes, which needs no role row. Under a note in Team Notes the
    sub-note is shared with the folder's readers, so it takes Editor on the folder, as filing a
    note there does (MIP-2872)."""
    folder_id = effective_folder_id(parent["note_id"])
    if folder_id is not None and is_team_folder(folder_id):
        role = get_folder_role(user_id, folder_id, parent["team_id"])
        return role is not None and role <= ROLE_EDITOR
    if get_effective_role(user_id, NOTE_TYPE, parent["note_id"]) is not None:
        return True
    if str(parent["owner_id"]) != str(user_id):
        return False
    node = (parent["note_id"], parent["folder_id"], parent["parent_note_id"])
    return not team_space_ids_among([node], parent["team_id"])


def _created_note(data):
    """The create answer, from the note's serialized fields."""
    return {
        "teamId": data["team"],
        "ownerId": data["owner"],
        "noteType": NOTE_TYPE,
        "noteId": data["note_id"],
        "parentNoteId": data["parent_note_id"],
        "folderId": data["folder_id"],
        "title": data["title"],
        "body": data["body"],
        "tsCreated": data["ts_created_at"],
        "tsUpdated": data["ts_updated_at"],
    }


def _replay_note(request, note_id):
    """The note an earlier create with this id made, if the caller can still read it."""
    if require_read_role(request.user.id, NOTE_TYPE, note_id):
        return None
    note = PersonalNoteMaster.objects.get(note_id=note_id)
    return Response(
        _created_note(PersonalNoteMasterSerializer(note).data), status=status.HTTP_201_CREATED
    )


class PersonalNoteMasterView(AuthenticatedAPIView):
    def post(self, request, *args, **kwargs):
        """Create a note. With `correlation_id` (a UUID) the same request can be sent again: the
        answer is the note the first one made (`services/create_correlation`)."""
        return create_once(request, KIND_NOTE, replay=_replay_note, create=self._create)

    def _create(self, request, correlation):
        request_user_id = request.user.id

        data = {
            "team": request.data.get("team_id"),
            "owner": request.data.get("user_id"),
            "title": request.data.get("title"),
            "body": request.data.get("body"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["owner"])):
            return res

        # Tier quota: monthly note-creation cap (shared across
        # personal / task / chat notes).
        if res := check_monthly_creation_quota(request_user_id, NOTE_CREATE_KEY, "note_create"):
            return res

        data["parent_note_id"] = request.data.get("parent_note_id")
        # The note's team is the client's until a team folder or a parent names it.
        team_from_request = True
        # A skill's text belongs to the Skills editor (MIP-2040): nothing is nested under its body
        # note, whose sub-pages would be indexed and listed as ordinary notes (MIP-2191).
        if data["parent_note_id"] is not None and PersonalNoteMaster.skill_body_ids(
            [data["parent_note_id"]]
        ):
            return Response(
                {
                    "error": "A skill's note takes no sub-notes. Create the note at the top "
                    "level of My Notes instead."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Optional folder placement — "New note here" on a sidebar
        # folder. A PERSONAL folder must be the caller's own, so a note
        # can't be filed into someone else's sidebar. A TEAM folder is
        # shared by design, so the gate there is the folder's role
        # (editor+) rather than ownership — that is what lets anyone
        # write in a public Team Notes folder.
        folder_id = request.data.get("folder_id")
        if folder_id is not None:
            # Scoped by folder id alone, and the folder's OWN team is then
            # taken as the note's. A team folder shared with the caller's
            # team belongs to the host, so a lookup scoped to the team the
            # client is currently viewing failed to find it — and had it
            # succeeded, the note would have been filed under the wrong
            # team, where the folder's own listing does not look for it.
            # The role check below is what decides whether they may write
            # there; it does not become laxer for being asked about the
            # right team.
            folder = (
                PersonalNoteFolder.objects.filter(folder_id=folder_id)
                .values("scope", "team_id")
                .first()
            )
            if folder is None:
                return Response(
                    {"error": "Target folder not found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            folder_scope = folder["scope"]
            if folder_scope == PersonalNoteFolder.SCOPE_SKILL:
                # The hidden folder a skill's body lives in is not a place to file notes
                # (MIP-2191); to the caller it is not a folder at all.
                return Response(
                    {"error": "Target folder not found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if folder_scope == PersonalNoteFolder.SCOPE_TEAM:
                role = get_folder_role(request_user_id, folder_id, folder["team_id"])
                if role is None or role > ROLE_EDITOR:
                    return Response(
                        {"error": "You do not have permission to add notes to that folder."},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                data["team"] = str(folder["team_id"])
                team_from_request = False
            elif not PersonalNoteFolder.objects.filter(
                folder_id=folder_id, team=data["team"], owner=data["owner"]
            ).exists():
                return Response(
                    {"error": "Target folder not found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        data["folder_id"] = folder_id

        # A sub-note follows its root's space, and every walk over that space stays within
        # one team: it is stored in its parent's team, whichever team the client is viewing,
        # and adding it takes the right to read the parent (MIP-2857).
        if data["parent_note_id"] is not None:
            parent = (
                PersonalNoteMaster.objects.filter(note_id=as_int(data["parent_note_id"]))
                .values("note_id", "team_id", "owner_id", "folder_id", "parent_note_id")
                .first()
            )
            if parent is None or not _may_nest_under(request_user_id, parent):
                return Response(
                    {"error": "Parent note not found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if parent["team_id"] is not None:
                if folder_id is not None and str(parent["team_id"]) != str(data["team"]):
                    return Response(
                        {"error": "Target folder not found."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                data["team"] = str(parent["team_id"])
                # Under a note of their own, the caller still has to take part in its team.
                team_from_request = str(parent["owner_id"]) == str(request_user_id)

        if team_from_request and (
            res := require_team_participant_or_response(request.user, data["team"])
        ):
            return res

        serializer = PersonalNoteMasterSerializer(data=data)
        if serializer.is_valid():
            try:
                # Wrap the database operations in a transaction
                with transaction.atomic():
                    correlation.take()

                    # First, create the main note
                    # The serializer's save() method will call its .create() method
                    serializer.save()

                    note = _created_note(serializer.data)

                    # Second, create the associated role for that note
                    team_obj = TeamMaster.objects.get(team_id=data["team"])
                    NotePermissionMaster.objects.create(
                        team=team_obj,
                        user=CustomUser.objects.get(id=request_user_id),
                        note_id=note["noteId"],
                        note_type=NOTE_TYPE,
                        role_id=ROLE_OWNER,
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

                    correlation.done(note["noteId"], data["team"])

            except Taken:
                raise
            except Exception as e:
                # The cause goes to the log, not to the client (MIP-622).
                return error_response(
                    "personal note create failed", e, message="Failed to create note and role."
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

        try:
            note = PersonalNoteMaster.objects.get(note_id=data["note_id"])
        except PersonalNoteMaster.DoesNotExist:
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
            request.data, stored_values(note, PERSONAL_NOTE_SERVER_OWNED_FIELDS)
        ):
            return res
        update_data = {key: data[key] for key in ("title", "body") if key in data}
        previous_body = note.body

        # Walk the BlockNote body and compute the three mention lists,
        # mirroring task_views.py PUT. `newly_*` drives the per-user
        # toast, `all_*` is what the ActivityFact row stores so prior
        # recipients keep their feed entry, and `removed_*` tells the
        # handler to DELETE the row when the body is mention-free.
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

            # Suppress mention notifications for PERSONAL notes only.
            #
            # A personal note has no implicit access, so an @mention in an
            # unshared one pinged the recipient about something that 403s
            # — noise with no recourse. Those are filtered to the people
            # the note actually reaches, and the rest come back as
            # `nonMemberMentions` so the author is offered the share.
            #
            # TEAM notes must keep notifying EVERYONE mentioned, including
            # people not yet in the folder. A team note is a shared
            # surface: being mentioned into one is how you find out it
            # exists, and the author gets the "add them" prompt to close
            # the access gap. Filtering them by folder reach — which an
            # earlier version of this did — meant a mention into a private
            # folder reached nobody and the recipient never learned of it.
            if not is_team_folder(effective_folder_id(note.note_id)):
                reachable = reachable_mentions(full_mentioned, personal_note_id=note.note_id)
                newly_mentioned_user_ids = [u for u in newly_mentioned_user_ids if u in reachable]
                all_mentioned_user_ids = [u for u in all_mentioned_user_ids if u in reachable]

        serializer = PersonalNoteMasterSerializer(note, data=update_data, partial=True)
        if serializer.is_valid():
            serializer.save()
            # Snapshot the post-save state. The helper handles
            # same-session coalescing internally.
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
                # Version write failure shouldn't fail the user's save.
                # Log and continue.
                logger.warning(
                    "NoteVersion snapshot failed for personal note %s: %s",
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
                    # Team-folder notes carry an ACL, so a mention can
                    # land on someone who'll 403 on open. Unfiled and
                    # personal-folder notes resolve to [] — sharing
                    # those is the per-note dialog's job, not membership.
                    "nonMemberMentions": non_member_mentions(
                        newly_mentioned_user_ids,
                        folder_id=effective_folder_id(note.note_id),
                        personal_note_id=note.note_id,
                        exclude_user_ids=[request_user_id],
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

        try:
            delete_note(team_id=data["team"], family="personal", note_id=data["note_id"])
        except DeleteRefused as refused:
            return Response({"error": refused.message, **refused.extra}, status=refused.status)
        return Response(
            {"message": "Note deleted successfully."},
            status=status.HTTP_204_NO_CONTENT,
        )


class SinglePersonalNoteView(AuthenticatedAPIView):
    def get(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.GET.get("team_id"),
            "note_id": request.GET.get("note_id"),
        }

        if res := validate_request_data(data):
            return res

        # 404 if missing, 403 if no access — `require_read_role` does
        # both checks in the right order so the existing single-note
        # not-found contract still returns 404.
        if res := require_read_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"]):
            return res

        role = get_effective_role(request_user_id, NOTE_TYPE, data["note_id"], data["team"])

        personal_notes = (
            PersonalNoteMaster.objects.filter(team=data["team"], note_id=data["note_id"])
            .annotate(
                noteType=Value(NOTE_TYPE, output_field=IntegerField()),
                roleId=Value(role, output_field=IntegerField()),
                teamId=F("team"),
                ownerId=F("owner"),
                noteId=F("note_id"),
                parentNoteId=F("parent_note_id"),
                folderId=F("folder_id"),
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
                "folderId",
                "title",
                "body",
                "tsCreated",
                "tsUpdated",
                "tsEdited",
                "bodyFormat",
            )
        )

        if len(personal_notes) == 0:
            return Response(
                {"error": "Note not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(personal_notes[0], status=status.HTTP_200_OK)


class PersonalNoteAttachmentView(AuthenticatedAPIView):
    def post(self, request):
        request_user_id = request.user.id

        data = {
            "note": request.data.get("note_id"),
            "uploader": request.data.get("uploader"),
            "note_attachment_url": request.FILES.get("note_attachment_file"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["uploader"])):
            return res

        if res := require_write_role(request_user_id, NOTE_TYPE, data["note"]):
            return res

        upload, res = check_attachment_upload(request.user, data["note_attachment_url"])
        if res:
            return res
        data["note_attachment_url"] = upload.file

        serializer = PersonalNoteAttachmentFactSerializer(data=data)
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
