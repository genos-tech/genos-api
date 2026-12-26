from django.db.models import F, IntegerField, Value
from rest_framework import status
from rest_framework.response import Response

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.recent_note_models import NoteRecentMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.services import activity_seen
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.note_role import readable_note_ids, readable_note_ref
from origin.views.utils.request_validators import validate_request_data, validate_request_user
from origin.views.utils.scope_guards import team_note_rows

# How many recent notes the meta endpoint returns (the sidebar shows 8, and a
# "More" row reveals the rest, MIP-1435).
RECENT_NOTES_CAP = 20
# How many rows are kept per (user, team): older ones are trimmed on every
# record-open, so the table stays small and the meta endpoint never has to
# consider more than this many candidates. It is more than the CAP because a
# row outlives its note (a deleted note, access that ended): those rows must
# not take slots from notes the user can still open.
RECENT_NOTES_KEEP = 40


class RecordNoteOpenView(AuthenticatedAPIView):
    """
    Record that a user has just opened a note.

    POST upserts a NoteRecentMaster row keyed on (user, team, note_type,
    note_id). Because `ts_opened_at` uses `auto_now=True`, save() bumps it
    on every call so subsequent ordering by `-ts_opened_at` reflects the
    real most-recently-opened sequence. After the upsert we trim any
    rows beyond `RECENT_NOTES_KEEP` for that (user, team) so the table
    stays bounded.
    """

    def post(self, request):
        request_user_id = request.user.id

        data = {
            "team": request.data.get("team_id"),
            "user": request.data.get("user_id"),
            "note_id": request.data.get("note_id"),
            "note_type": request.data.get("note_type"),
        }

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user"])):
            return res

        # Opening a note is what this records, so it has to be one the
        # caller can open: the recents list shows its title.
        ref = readable_note_ref(request_user_id, data["note_id"], data["note_type"])
        if ref is None:
            return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
        data["note_id"], data["note_type"] = ref

        # A Genos Skill's body note is opened by the Skills editor, not as a note: it is never
        # recorded, so it cannot appear in Recent notes (MIP-2121). The answer keeps its shape.
        if data["note_type"] == 1 and PersonalNoteMaster.skill_body_ids([data["note_id"]]):
            read_ids = activity_seen.safely(
                activity_seen.mark_note_activity_read,
                request_user_id,
                data["note_type"],
                data["note_id"],
            )
            return Response(
                {
                    "message": "Skill notes are not recorded as recent.",
                    "noteId": data["note_id"],
                    "noteType": data["note_type"],
                    "tsOpenedAt": None,
                    "readActivityIds": read_ids,
                },
                status=status.HTTP_200_OK,
            )

        # `get_or_create` + an explicit `save()` on the existing branch is
        # used (instead of `update_or_create(defaults={})`) so we never
        # depend on Django version-specific behaviour around whether an
        # empty `defaults` triggers a `save()` that fires the
        # `auto_now=True` field — calling save() ourselves bumps
        # `ts_opened_at` deterministically.
        recent, created = NoteRecentMaster.objects.get_or_create(
            team_id=data["team"],
            user_id=data["user"],
            note_type=data["note_type"],
            note_id=data["note_id"],
        )
        if not created:
            recent.save()

        # Trim oldest rows beyond the cap. We compute the IDs we want to
        # keep first, then delete everything else for this (user, team).
        ids_to_keep = list(
            NoteRecentMaster.objects.filter(team=data["team"], user=data["user"])
            .order_by("-ts_opened_at")
            .values_list("id", flat=True)[:RECENT_NOTES_KEEP]
        )
        NoteRecentMaster.objects.filter(team=data["team"], user=data["user"]).exclude(
            id__in=ids_to_keep
        ).delete()

        # Seen now: the note's unread activity for the caller is read (MIP-1421).
        read_ids = activity_seen.safely(
            activity_seen.mark_note_activity_read,
            request_user_id,
            recent.note_type,
            recent.note_id,
        )
        return Response(
            {
                "message": "Note open recorded.",
                "noteId": recent.note_id,
                "noteType": recent.note_type,
                "tsOpenedAt": recent.ts_opened_at,
                "readActivityIds": read_ids,
            },
            status=status.HTTP_200_OK,
        )


class AllRecentNotesMetaView(AuthenticatedAPIView):
    """
    Return metadata for the user's most-recently-opened notes for the
    given team, grouped by type. Each item carries a `tsOpenedAt` field
    so the frontend can sort the three arrays into one flat list by
    recency.
    """

    def get(self, request):
        request_user_id = request.user.id

        data = {"team_id": request.GET.get("team_id"), "user_id": request.GET.get("user_id")}

        if res := validate_request_data(data):
            return res

        if res := validate_request_user(str(request_user_id), str(data["user_id"])):
            return res

        recents = list(
            team_note_rows(
                NoteRecentMaster.objects.filter(user=data["user_id"]),
                request_user_id,
                data["team_id"],
            )
            .order_by("-ts_opened_at")
            .values("note_id", "note_type", "ts_opened_at")[:RECENT_NOTES_KEEP]
        )

        # Only notes the user can still open; access may have gone since, and a deleted note
        # has no access row. The cap counts what is left, so those rows take no slot.
        readable = {
            note_type: readable_note_ids(
                request_user_id,
                note_type,
                [r["note_id"] for r in recents if r["note_type"] == note_type],
            )
            for note_type in (1, 2, 3)
        }
        # A skill's body note recorded before the record rule existed is dropped here too, so the
        # cap counts what is shown (MIP-2121).
        readable[1] = set(readable[1]) - PersonalNoteMaster.skill_body_ids(readable[1])
        shown = [r for r in recents if r["note_id"] in readable.get(r["note_type"], ())][
            :RECENT_NOTES_CAP
        ]

        # Map (note_type, note_id) -> ts_opened_at so we can attach the
        # open-timestamp to each metadata row after we fan out per type.
        opened_at_by_key = {(r["note_type"], r["note_id"]): r["ts_opened_at"] for r in shown}
        personal_note_ids, task_note_ids, chat_note_ids = (
            [r["note_id"] for r in shown if r["note_type"] == note_type] for note_type in (1, 2, 3)
        )

        result = {
            "personalNotes": [],
            "taskNotes": [],
            "chatNotes": [],
        }

        if personal_note_ids:
            personal_notes = (
                PersonalNoteMaster.objects.filter(note_id__in=personal_note_ids)
                .annotate(
                    noteType=Value(1, output_field=IntegerField()),
                    noteId=F("note_id"),
                    parentNoteId=F("parent_note_id"),
                    tsCreated=F("ts_created_at"),
                    tsUpdated=F("ts_updated_at"),
                    bodyFormat=F("body_format"),
                )
                .values(
                    "noteType",
                    "noteId",
                    "parentNoteId",
                    "title",
                    "tsCreated",
                    "tsUpdated",
                    "bodyFormat",
                )
            )
            result["personalNotes"] = [
                {**n, "tsOpenedAt": opened_at_by_key.get((1, n["noteId"]))} for n in personal_notes
            ]

        if task_note_ids:
            task_notes = (
                TaskNoteMaster.objects.filter(note_id__in=task_note_ids)
                .select_related("project", "task")
                .annotate(
                    noteType=Value(2, output_field=IntegerField()),
                    noteId=F("note_id"),
                    parentNoteId=F("parent_note_id"),
                    taskId=F("task"),
                    projectId=F("project"),
                    projectName=F("project__project_name"),
                    taskTitle=F("task__title"),
                    tsUpdated=F("ts_updated_at"),
                    bodyFormat=F("body_format"),
                )
                .values(
                    "noteType",
                    "noteId",
                    "parentNoteId",
                    "projectId",
                    "taskId",
                    "projectName",
                    "taskTitle",
                    "title",
                    "tsUpdated",
                    "bodyFormat",
                )
            )
            result["taskNotes"] = [
                {**n, "tsOpenedAt": opened_at_by_key.get((2, n["noteId"]))} for n in task_notes
            ]

        if chat_note_ids:
            chat_notes = (
                ChatNoteMaster.objects.filter(note_id__in=chat_note_ids)
                .annotate(
                    noteType=Value(3, output_field=IntegerField()),
                    noteId=F("note_id"),
                    parentNoteId=F("parent_note_id"),
                    chatType=F("chat_type"),
                    chatId=F("channel_id"),
                    isThread=F("is_thread"),
                    threadId=F("thread_root_id"),
                    tsUpdated=F("ts_updated_at"),
                    bodyFormat=F("body_format"),
                )
                .values(
                    "noteType",
                    "noteId",
                    "parentNoteId",
                    "chatType",
                    "chatId",
                    "isThread",
                    "threadId",
                    "title",
                    "tsUpdated",
                    "bodyFormat",
                )
            )
            result["chatNotes"] = [
                {**n, "tsOpenedAt": opened_at_by_key.get((3, n["noteId"]))} for n in chat_notes
            ]

        return Response(result, status=status.HTTP_200_OK)
