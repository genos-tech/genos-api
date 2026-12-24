"""Tags on notes (MIP-3276): the team's vocabulary, and the tags of each note.

`NoteTagView` is the vocabulary, one per team, shared by personal, team, shared, task and chat
notes. Anyone in the team may add a tag (two people naming the same one converge on a single row);
renaming, recolouring or deleting one changes it for every note that carries it, so that stays with
its creator and the team owner, as it does for folder tags. The three defaults (Decision,
Findings, Plan) can be renamed and recoloured but not deleted.

`NoteTagLinksView` lists which tags the caller's notes carry, in one request: the sidebars filter
by tag without a request per note. It answers only for notes the caller can read.

`NoteTagLinkView` sets the tags on ONE note. It takes what editing the note takes: the note's
write role, and membership of the note's team (the tags are that team's own).

Surfaces other than REST (the agent tools, MCP) go through `services/note_tags.py` as well.
"""

from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.team_models import TeamMaster
from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.services import note_tags
from origin.services.archive import archived_note_refusal
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    note_team_id,
    readable_note_ids,
    require_write_role,
)
from origin.views.utils.request_validators import as_int, as_uuid, validate_request_data
from origin.views.utils.scope_guards import is_live_team_member

FAMILY_OF_CODE = {NOTE_TYPE_PERSONAL: "personal", NOTE_TYPE_TASK: "task", NOTE_TYPE_CHAT: "chat"}


def _not_a_member():
    return Response(
        {"error": "You are not a member of this team."}, status=status.HTTP_403_FORBIDDEN
    )


def _can_edit_vocabulary(tag: NoteTag, user_id) -> bool:
    """The tag's creator, with the team owner as the backstop (the creator of a default is no
    one, and a creator may have left)."""
    if tag.created_by_id is not None and str(tag.created_by_id) == str(user_id):
        return True
    return TeamMaster.objects.filter(team_id=tag.team_id, owner=user_id).exists()


def _get_tag(tag_id, team_id, user_id) -> NoteTag:
    """One of the tags of a team the user belongs to. Raises DoesNotExist for a tag that is not
    there, is another team's, or whose team the user is not in: one answer for all three."""
    team = as_uuid(team_id)
    if team is None or not is_live_team_member(team, user_id):
        raise NoteTag.DoesNotExist
    return NoteTag.objects.get(tag_id=as_int(tag_id), team=team)


class NoteTagView(AuthenticatedAPIView):
    def get(self, request):
        """The team's whole vocabulary, defaults first, with how many notes carry each."""
        data = {"team_id": as_uuid(request.GET.get("team_id"))}
        if res := validate_request_data(data):
            return res
        if not is_live_team_member(data["team_id"], request.user.id):
            return _not_a_member()

        tags = note_tags.vocabulary(data["team_id"])
        usage = note_tags.usage_counts(t.tag_id for t in tags)
        return Response(
            [{**note_tags.tag_dict(t), "noteCount": usage.get(t.tag_id, 0)} for t in tags],
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        data = {
            "team_id": as_uuid(request.data.get("team_id")),
            "name": request.data.get("name"),
        }
        if res := validate_request_data(data):
            return res
        if not is_live_team_member(data["team_id"], request.user.id):
            return _not_a_member()
        try:
            name = note_tags.clean_name(data["name"])
        except note_tags.NoteTagError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # Idempotent: the vocabulary is shared, so two people naming the same tag converge on one.
        note_tags.ensure_default_tags(data["team_id"])
        tag = NoteTag.objects.filter(team=data["team_id"], name__iexact=name).first()
        if tag is None:
            tag = NoteTag.objects.create(
                team_id=data["team_id"],
                name=name,
                color=request.data.get("color"),
                text_color=request.data.get("text_color"),
                created_by_id=request.user.id,
            )
        return Response(note_tags.tag_dict(tag), status=status.HTTP_201_CREATED)

    def put(self, request):
        """Rename and/or recolour a tag: for every note that carries it."""
        data = {
            "team_id": request.data.get("team_id"),
            "tag_id": request.data.get("tag_id"),
        }
        if res := validate_request_data(data):
            return res
        try:
            tag = _get_tag(data["tag_id"], data["team_id"], request.user.id)
        except NoteTag.DoesNotExist:
            return Response({"error": "Tag not found."}, status=status.HTTP_404_NOT_FOUND)
        if not _can_edit_vocabulary(tag, request.user.id):
            return Response(
                {"error": "Only the tag's creator or the team owner can edit it."},
                status=status.HTTP_403_FORBIDDEN,
            )

        old_name = tag.name
        name = request.data.get("name")
        if name is not None:
            try:
                name = note_tags.clean_name(name)
            except note_tags.NoteTagError as e:
                return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
            # (team, name) is unique, and "decision" is "Decision": refuse with something to act on.
            # The defaults count even if nobody has asked for the list yet.
            note_tags.ensure_default_tags(tag.team_id)
            if (
                NoteTag.objects.filter(team=tag.team_id, name__iexact=name)
                .exclude(tag_id=tag.tag_id)
                .exists()
            ):
                return Response(
                    {"error": "A tag with that name already exists."},
                    status=status.HTTP_409_CONFLICT,
                )
            tag.name = name
        # Key presence, so a rename does not silently clear the colour.
        if "color" in request.data:
            tag.color = request.data.get("color")
        if "text_color" in request.data:
            tag.text_color = request.data.get("text_color")
        renamed = name is not None and name.casefold() != old_name.casefold()
        tag.save()
        # Every client's note lists carry the chip, so tell all three families' feeds.
        note_tags.bump_all_families(tag.team_id)
        if renamed:
            # The search index holds the name (MIP-3277).
            note_tags.reindex_notes(note_tags.linked_notes([tag.tag_id]))
        return Response(note_tags.tag_dict(tag), status=status.HTTP_200_OK)

    def delete(self, request):
        """Remove a tag from the vocabulary and from every note."""
        data = {
            "team_id": request.GET.get("team_id"),
            "tag_id": request.GET.get("tag_id"),
        }
        if res := validate_request_data(data):
            return res
        try:
            tag = _get_tag(data["tag_id"], data["team_id"], request.user.id)
        except NoteTag.DoesNotExist:
            return Response({"error": "Tag not found."}, status=status.HTTP_404_NOT_FOUND)
        if not _can_edit_vocabulary(tag, request.user.id):
            return Response(
                {"error": "Only the tag's creator or the team owner can delete it."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if tag.default_key is not None:
            return Response(
                {"error": "A default tag can be renamed or recoloured, not deleted."},
                status=status.HTTP_409_CONFLICT,
            )

        team_id = tag.team_id
        with transaction.atomic():
            affected = note_tags.linked_notes([tag.tag_id])
            NoteTagLink.objects.filter(tag=tag).delete()
            tag.delete()
            note_tags.reindex_notes(affected)
        note_tags.bump_all_families(team_id)
        return Response({"message": "Tag deleted."}, status=status.HTTP_200_OK)


class NoteTagLinksView(AuthenticatedAPIView):
    """Which tags the notes of a team carry, for the notes the caller can read."""

    def get(self, request):
        data = {"team_id": as_uuid(request.GET.get("team_id"))}
        if res := validate_request_data(data):
            return res
        if not is_live_team_member(data["team_id"], request.user.id):
            return _not_a_member()

        links = NoteTagLink.objects.filter(tag__team=data["team_id"])
        if request.GET.get("tag_id") not in (None, ""):
            links = links.filter(tag_id=as_int(request.GET.get("tag_id")))

        by_note: dict[tuple[int, int], list[int]] = {}
        for tag_id, note_type, note_id in links.values_list("tag_id", "note_type", "note_id"):
            by_note.setdefault((note_type, note_id), []).append(tag_id)

        out = []
        for note_type in (NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK, NOTE_TYPE_CHAT):
            ids = [note_id for (code, note_id) in by_note if code == note_type]
            for note_id in sorted(readable_note_ids(request.user.id, note_type, ids)):
                out.append(
                    {
                        "noteType": note_type,
                        "noteId": note_id,
                        "tagIds": sorted(by_note[(note_type, note_id)]),
                    }
                )
        return Response(out, status=status.HTTP_200_OK)


class NoteTagLinkView(AuthenticatedAPIView):
    """Set the tags on ONE note."""

    def put(self, request):
        data = {
            "note_type": as_int(request.data.get("note_type")),
            "note_id": as_int(request.data.get("note_id")),
        }
        if res := validate_request_data(data):
            return res
        if "tag_ids" not in request.data:
            return Response({"error": "tag_ids is required."}, status=status.HTTP_400_BAD_REQUEST)
        tag_ids = request.data.get("tag_ids") or []
        if not isinstance(tag_ids, list):
            return Response(
                {"error": "tag_ids must be a list."}, status=status.HTTP_400_BAD_REQUEST
            )
        if data["note_type"] not in note_tags.NOTE_TYPES:
            return Response({"error": "Unknown note_type."}, status=status.HTTP_400_BAD_REQUEST)

        # A note the caller cannot write is a note they cannot tag: 404 for no role at all, 403
        # for a reader, the answers every other note write gives.
        if res := require_write_role(request.user.id, data["note_type"], data["note_id"]):
            return res
        team_id = note_team_id(data["note_type"], data["note_id"])
        if not is_live_team_member(team_id, request.user.id):
            return _not_a_member()
        if refused := archived_note_refusal(
            FAMILY_OF_CODE[data["note_type"]], data["note_id"], request.user.id
        ):
            return Response({"error": refused}, status=status.HTTP_409_CONFLICT)

        try:
            tags = note_tags.resolve_ids(team_id, tag_ids)
            saved = note_tags.set_note_tags(team_id, data["note_type"], data["note_id"], tags)
        except note_tags.NoteTagError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response([note_tags.tag_dict(t) for t in saved], status=status.HTTP_200_OK)
