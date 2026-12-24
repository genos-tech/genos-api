from rest_framework import status
from rest_framework.response import Response

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.services.channel_scope import chat_note_member_q, departures

NOTE_TYPE_PERSONAL = 1
NOTE_TYPE_TASK = 2
NOTE_TYPE_CHAT = 3

ROLE_OWNER = 1
ROLE_EDITOR = 2
ROLE_VIEWER = 3


def get_explicit_role(user_id, note_type, note_id):
    """Return the role_id from NotePermissionMaster, or None if no row exists."""
    row = (
        NotePermissionMaster.objects.filter(user=user_id, note_type=note_type, note_id=note_id)
        .values_list("role_id", flat=True)
        .first()
    )
    return row


def get_effective_role(user_id, note_type, note_id, team_id=None):
    """
    Compute the effective role for a user on a note.

    1) Explicit NotePermissionMaster row wins.
    2) Otherwise, implicit access:
       - task notes: project members get **Editor** (task notes are a
         shared, collaboratively-edited surface within the project; the
         expectation is anyone with project access can edit them)
       - chat notes: chat members get **Editor**, for the same reason
         task notes do — a note hanging off a shared conversation is a
         shared surface, and granting only Viewer made every chat note
         read-only for everyone but its creator
       - personal notes: none, UNLESS the note is filed in a TEAM
         folder, in which case the folder carries the ACL (Team Notes —
         see `note_folder_role.py`). A personal note in a personal
         folder, or in no folder, still has no implicit access.
    3) Otherwise None (no access).

    Lower role_id is stronger (1=owner > 2=editor > 3=viewer). If both
    an explicit and an implicit access exist, the explicit row always
    wins (we return it on the first check above) — so a project member
    explicitly granted Viewer on a task note stays a Viewer, never gets
    auto-promoted to Editor via the implicit fallback.
    """
    if note_type == NOTE_TYPE_PERSONAL:
        # The body of a Genos Skill (MIP-2043): its roles come from the SKILL, never from a bare
        # row, so a stray Viewer row or a share cannot open it and an Editor row works only while
        # the person is a live member of the skill's team. Answered before the explicit row.
        # Local import: the skills service imports this module's constants.
        from origin.services.skills.service import skill_note_role  # noqa: PLC0415

        is_skill_body, skill_role = skill_note_role(user_id, note_id)
        if is_skill_body:
            return skill_role

    explicit = get_explicit_role(user_id, note_type, note_id)
    if explicit is not None:
        return explicit

    if note_type == NOTE_TYPE_TASK:
        try:
            note = TaskNoteMaster.objects.only("project_id").get(note_id=note_id)
        except TaskNoteMaster.DoesNotExist:
            return None
        if ProjectMembers.objects.filter(project=note.project_id, attendee=user_id).exists():
            return ROLE_EDITOR
        return None

    if note_type == NOTE_TYPE_CHAT:
        # Chat notes are keyed on the v3 `Channel` UUID. Whoever is in the note's chat gets
        # implicit **Editor**, by the ONE rule `channel_scope.chat_note_member_q` (MIP-1474): a
        # project chat is read by the people on the PROJECT (its channel-member row only mirrors
        # that, so a stray row opens nothing), a live channel of the kind the note was filed
        # under, an active member row for every other kind.
        #
        # Editor, not Viewer: Viewer made every chat note read-only for everyone except whoever
        # happened to create it (a note started from a DM couldn't be edited by the other
        # participant). Task notes have always granted project members Editor for the same reason.
        if (
            ChatNoteMaster.objects.filter(note_id=note_id)
            .filter(chat_note_member_q(user_id))
            .exists()
        ):
            return ROLE_EDITOR
        return None

    # Personal notes: implicit access only via a TEAM folder.
    #
    # `team_id` is deliberately NOT trusted here — it is optional on this
    # function and several callers omit it (require_write_role, and
    # NoteRoleCheckView, the Hocuspocus collab gate). The folder row
    # names its own team, so resolution stays correct either way.
    if note_type == NOTE_TYPE_PERSONAL:
        # Local import: note_folder_role imports the ROLE_* constants
        # from this module.
        from origin.views.utils.note_folder_role import (  # noqa: PLC0415
            effective_folder_id,
            get_folder_role,
        )

        folder_id = effective_folder_id(note_id)
        if folder_id is None:
            return None

        return get_folder_role(user_id, folder_id)

    return None


def readable_note_ref(user_id, note_id, note_type):
    """`(note_id, note_type)` as ints if the user can read that note, else None.

    Missing, unreadable and malformed all come back None, so a caller that
    answers 404 for all three says nothing about which one it was. The
    ints matter: `get_effective_role` compares `note_type` to int
    constants, and a JSON body may well send "2".
    """
    try:
        note_id, note_type = int(note_id), int(note_type)
    except (TypeError, ValueError):
        return None
    if not note_exists(note_type, note_id):
        return None
    if get_effective_role(user_id, note_type, note_id) is None:
        return None
    return note_id, note_type


def readable_note_ids(user_id, note_type, note_ids) -> set:
    """The subset of `note_ids` (all of one `note_type`) this user can read.

    The same answer `get_effective_role` gives one note at a time, in a
    fixed number of queries, for lists that name many notes at once.
    """
    note_ids = {int(n) for n in note_ids}
    if not note_ids or user_id is None:
        return set()

    readable: set[int] = set()
    if note_type == NOTE_TYPE_PERSONAL:
        # A skill body answers to its skill (`skill_note_role`, MIP-2190): resolved apart, and its
        # rows (a stray Viewer or Editor row, the owner's own) never count as a grant.
        bodies, skill_pairs = _skill_body_reader_pairs([user_id], note_ids)
        readable = {note for _, note in skill_pairs}
        note_ids -= bodies
        if not note_ids:
            return readable

    readable |= set(
        NotePermissionMaster.objects.filter(
            user=user_id, note_type=note_type, note_id__in=note_ids
        ).values_list("note_id", flat=True)
    )
    rest = note_ids - readable
    if not rest:
        return readable

    if note_type == NOTE_TYPE_TASK:
        member_of = ProjectMembers.objects.filter(attendee=user_id).values("project_id")
        readable |= set(
            TaskNoteMaster.objects.filter(note_id__in=rest, project__in=member_of).values_list(
                "note_id", flat=True
            )
        )
    elif note_type == NOTE_TYPE_CHAT:
        readable |= set(
            ChatNoteMaster.objects.filter(note_id__in=rest)
            .filter(chat_note_member_q(user_id))
            .values_list("note_id", flat=True)
        )
    elif note_type == NOTE_TYPE_PERSONAL:
        # Local import, as in `get_effective_role`.
        from origin.views.utils.note_folder_role import (  # noqa: PLC0415
            SCOPE_TEAM,
            effective_folder_ids,
            readable_team_folder_roles,
        )

        filed = {n: f for n, f in effective_folder_ids(rest).items() if f is not None}
        # One folder index per team, not one per note.
        teams = PersonalNoteFolder.objects.filter(
            folder_id__in=set(filed.values()), scope=SCOPE_TEAM
        ).values_list("team_id", flat=True)
        reachable = set()
        for team_id in set(teams):
            reachable |= set(readable_team_folder_roles(user_id, team_id))
        readable |= {note_id for note_id, folder_id in filed.items() if folder_id in reachable}

    return readable


def task_note_reader_pairs(user_ids, note_ids) -> set[tuple[str, int]]:
    """The `(user id, note id)` pairs, among these users and TASK notes, where the user can read
    the note: `get_effective_role(user, NOTE_TYPE_TASK, note) is not None` for many people and
    notes at once, in three queries however many (`readable_note_ids` takes one person).

    An explicit grant, or a `ProjectMembers` row on the note's project. The project's owner and a
    task's assignee or reporter are NOT readers of its notes unless they hold one of those: this
    is the note's rule, not `can_access_task`'s. `tests/test_mention_followups.py` pins it equal
    to `get_effective_role` and `readable_note_ids` over every kind of person, so the three
    cannot drift. Ids come back as strings (users) and ints (notes).
    """
    who = {str(u) for u in user_ids if u}
    wanted = set()
    for n in note_ids:
        try:
            wanted.add(int(n))
        except (TypeError, ValueError):
            continue
    if not who or not wanted:
        return set()

    pairs = {
        (str(user), note)
        for user, note in NotePermissionMaster.objects.filter(
            user__in=who, note_type=NOTE_TYPE_TASK, note_id__in=wanted
        ).values_list("user_id", "note_id")
    }
    projects = dict(
        TaskNoteMaster.objects.filter(note_id__in=wanted, project__isnull=False).values_list(
            "note_id", "project_id"
        )
    )
    if projects:
        members = {
            (str(user), project)
            for user, project in ProjectMembers.objects.filter(
                attendee__in=who, project_id__in=set(projects.values())
            ).values_list("attendee_id", "project_id")
        }
        pairs |= {
            (user, note)
            for note, project in projects.items()
            for user in who
            if (user, project) in members
        }
    return pairs


def _users_and_notes(user_ids, note_ids):
    """`(user ids as strings, note ids as ints)`, dropping what is not an id."""
    who = {str(u) for u in user_ids if u}
    wanted = set()
    for n in note_ids:
        try:
            wanted.add(int(n))
        except (TypeError, ValueError):
            continue
    return who, wanted


def _explicit_pairs(who, note_type, wanted) -> set[tuple[str, int]]:
    return {
        (str(user), note)
        for user, note in NotePermissionMaster.objects.filter(
            user__in=who, note_type=note_type, note_id__in=wanted
        ).values_list("user_id", "note_id")
    }


def _skill_body_reader_pairs(user_ids, note_ids):
    """`(skill body ids among the notes, who reads them)`: the batch form of `skill_note_role`."""
    # Local import: the skills service imports this module's constants.
    from origin.services.skills.service import skill_body_reader_pairs  # noqa: PLC0415

    return skill_body_reader_pairs(user_ids, note_ids)


def without_skill_bodies(note_ids) -> set[int]:
    """`note_ids` minus the notes that are a skill's body, for a caller that lets a personal note's
    OWNER read it on top of `readable_note_ids`: a skill body's owner reads only while on the
    skill's team (`skill_note_role`), which `readable_note_ids` answers for them (MIP-2190)."""
    from origin.services.skills.service import skill_body_ids  # noqa: PLC0415

    ids = {int(n) for n in note_ids}
    return ids - skill_body_ids(ids)


def personal_note_reader_pairs(user_ids, note_ids) -> set[tuple[str, int]]:
    """The `(user id, note id)` pairs, among these users and PERSONAL notes, where the user can
    read the note, in a fixed number of queries however many people and notes (MIP-1599).

    The rule is the feed's (`activity_surface_access`) and the product's: an explicit grant, the
    note's owner (a personal note's whole ACL, `acl.may_read_note`), or a reader of the TEAM
    folder the note is filed in (`get_effective_role`, which resolves the folder chain).
    `tests/test_mention_leftovers.py` pins it equal to both over every kind of person.
    """
    who, wanted = _users_and_notes(user_ids, note_ids)
    if not who or not wanted:
        return set()
    # A skill body answers to its skill (`skill_note_role`, MIP-2190), not to the rows below.
    bodies, pairs = _skill_body_reader_pairs(who, wanted)
    wanted -= bodies
    if not wanted:
        return pairs
    pairs |= _explicit_pairs(who, NOTE_TYPE_PERSONAL, wanted)
    rows = list(
        PersonalNoteMaster.objects.filter(note_id__in=wanted).values_list(
            "note_id", "owner_id", "team_id", "folder_id", "parent_note_id"
        )
    )
    for note, owner, *_ in rows:
        if owner is not None and str(owner) in who:
            pairs.add((str(owner), note))
    # Local import: note_folder_role imports the ROLE_* constants from this module.
    from origin.views.utils.note_folder_role import (  # noqa: PLC0415
        effective_folder_ids,
        team_folder_reader_pairs,
    )

    placed = [(note, team, folder, parent) for note, _, team, folder, parent in rows]
    filed = {n: f for n, f in effective_folder_ids(wanted, placed).items() if f is not None}
    if filed:
        readers = team_folder_reader_pairs(who, set(filed.values()))
        pairs |= {
            (user, note)
            for note, folder in filed.items()
            for user in who
            if (user, folder) in readers
        }
    return pairs


def chat_note_reader_pairs(user_ids, note_ids) -> set[tuple[str, int]]:
    """The `(user id, note id)` pairs, among these users and CHAT notes, where the user can read
    the note, in at most five queries however many people and notes (MIP-1599).

    An explicit grant, or the chat's own readers by `channel_scope.chat_note_member_q` written
    over many people: the note's channel is live and of the kind the note was filed under, and
    the person is a live member of it, a project chat being read by the PROJECT's people (its
    channel-member row only mirrors that). The note's author is no exception (#766).
    `tests/test_mention_leftovers.py` pins it equal to `get_effective_role` and the feed's gate.
    """
    from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember

    who, wanted = _users_and_notes(user_ids, note_ids)
    if not who or not wanted:
        return set()
    pairs = _explicit_pairs(who, NOTE_TYPE_CHAT, wanted)
    notes = list(
        ChatNoteMaster.objects.filter(note_id__in=wanted, channel_id__isnull=False).values_list(
            "note_id", "channel_id", "chat_type", "team_id"
        )
    )
    if not notes:
        return pairs
    channels = {
        channel: (kind, project)
        for channel, kind, project in Channel.objects.filter(
            id__in={c for _, c, _, _ in notes}, is_deleted=False
        ).values_list("id", "kind", "project_id")
    }
    # The note's chat, when it is live and of the kind the note was filed under.
    chat_of = {
        note: channel
        for note, channel, chat_type, _ in notes
        if channel in channels and channels[channel][0] == chat_type
    }
    # A direct chat's note of a team the person has left is not opened by the chat (MIP-3736).
    team_of = {
        note: str(team)
        for note, _, _, team in notes
        if note in chat_of and channels[chat_of[note]][0] == ChannelKind.DM
    }
    left = departures(who, set(team_of.values())) if team_of else set()
    plain = {c for c in chat_of.values() if channels[c][0] != ChannelKind.PM}
    projects = {channels[c][1] for c in chat_of.values() if channels[c][0] == ChannelKind.PM}
    in_channel = (
        {
            (str(user), channel)
            for channel, user in ChannelMember.objects.filter(
                channel_id__in=plain, user_id__in=who, is_deleted=False
            ).values_list("channel_id", "user_id")
        }
        if plain
        else set()
    )
    on_project = (
        {
            (str(user), project)
            for user, project in ProjectMembers.objects.filter(
                attendee_id__in=who, project_id__in={p for p in projects if p is not None}
            ).values_list("attendee_id", "project_id")
        }
        if projects - {None}
        else set()
    )
    for note, channel in chat_of.items():
        kind, project = channels[channel]
        for user in who:
            if (
                (user, project) in on_project
                if kind == ChannelKind.PM
                else (user, channel) in in_channel and (str(user), team_of.get(note)) not in left
            ):
                pairs.add((user, note))
    return pairs


def note_reader_pairs(user_ids, note_type, note_ids) -> set[tuple[str, int]]:
    """The `(user id, note id)` pairs where the user can read the note, whatever its type: the
    batch form of `get_effective_role(...) is not None` for many people and notes at once.
    Ids come back as strings (users) and ints (notes)."""
    if note_type == NOTE_TYPE_TASK:
        return task_note_reader_pairs(user_ids, note_ids)
    if note_type == NOTE_TYPE_CHAT:
        return chat_note_reader_pairs(user_ids, note_ids)
    if note_type == NOTE_TYPE_PERSONAL:
        return personal_note_reader_pairs(user_ids, note_ids)
    return set()


def note_exists(note_type, note_id):
    if note_type == NOTE_TYPE_PERSONAL:
        return PersonalNoteMaster.objects.filter(note_id=note_id).exists()
    if note_type == NOTE_TYPE_TASK:
        return TaskNoteMaster.objects.filter(note_id=note_id).exists()
    if note_type == NOTE_TYPE_CHAT:
        return ChatNoteMaster.objects.filter(note_id=note_id).exists()
    return False


def note_team_id(note_type, note_id):
    """The team a note belongs to, or None if there is no such note."""
    model = {
        NOTE_TYPE_PERSONAL: PersonalNoteMaster,
        NOTE_TYPE_TASK: TaskNoteMaster,
        NOTE_TYPE_CHAT: ChatNoteMaster,
    }.get(note_type)
    if model is None:
        return None
    return model.objects.filter(note_id=note_id).values_list("team_id", flat=True).first()


def _note_not_found():
    return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)


def require_read_role(user_id, note_type, note_id, team_id=None):
    """Return a 403/404 Response if the user can't read; else None.

    A caller with no role gets 403 ONLY when the note is in a team they belong to: the frontend's
    access-request panel (`NoteOpenFailure`, `chatListItemForActivity`) reads that 403 as "the note
    exists and you have no role on it", which is the teammate it is for (MIP-1512). For a caller
    outside the note's own team (the team named in the request is ignored; the note's row decides)
    the answer is the 404 a missing note gets, so the id space of other teams cannot be walked.
    """
    note_team = note_team_id(note_type, note_id)
    if note_team is None:
        return _note_not_found()
    role = get_effective_role(user_id, note_type, note_id, team_id)
    if role is None:
        # Local import: note_folder_role imports the ROLE_* constants from this module.
        from origin.views.utils.note_folder_role import is_team_member  # noqa: PLC0415

        if not is_team_member(note_team, user_id):
            return _note_not_found()
        return Response(
            {"error": "You do not have access to this note."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def require_write_role(user_id, note_type, note_id, team_id=None):
    """Return a 403/404 Response if the user can't edit/delete; else None.

    A caller with NO role on the note answers 404 like a missing note (same body), so a write
    cannot be used to find which note ids exist; a caller who can read it but not write it gets
    403, since they already know it is there (MIP-1512).
    """
    if not note_exists(note_type, note_id):
        return _note_not_found()
    role = get_effective_role(user_id, note_type, note_id, team_id)
    if role is None:
        return _note_not_found()
    if role > ROLE_EDITOR:
        return Response(
            {"error": "You do not have permission to modify this note."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def delete_note_permissions(note_type, note_id):
    """Remove orphan NotePermissionMaster rows for a deleted note."""
    NotePermissionMaster.objects.filter(note_type=note_type, note_id=note_id).delete()
