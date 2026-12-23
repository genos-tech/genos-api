"""The four places a mention group can be linked to, as small adapters (MIP-2939, spec 3.6).

Each adapter reuses the place's own write path, so a person a link adds or removes gets exactly the
side effects a hand invite gives: receivers on the member rows (project chat mirror, cache,
search-ACL dirty marks), `push_channel_appeared`, `push_membership_removed`, purge on removal.

The adapters never change an existing row (a person already in keeps their role), never remove an
owner, and never touch an archived or deleted place. They do no permission check of their own
beyond `can_manage` / `can_see`, which the link API calls with the acting person.
"""

from __future__ import annotations

import uuid

from django.db import transaction

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import MentionGroupLink
from origin.models.common.security_event_models import SecurityAction
from origin.models.note.common_note_models import NoteFolderPermission, NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.acl_dirty import mark_channels_dirty
from origin.services import huddles
from origin.services.member_roles import can_manage, resolve_gm_role, resolve_project_role
from origin.services.security_events import record_security_event, user_label

ROLE_OWNER = 1
ROLE_EDITOR = 2
ROLE_VIEWER = 3


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


class Place:
    """Base class. `team_id` is the GROUP's team; `load` returns None unless the place exists and
    belongs to that same team (team equality checked on both sides)."""

    target_type = ""
    roles: tuple = ()
    default_role = ""

    def __init__(self, target_id, team_id):
        self.target_id = str(target_id)
        self.team_id = team_id

    # -- to implement ----------------------------------------------------
    def load(self):
        raise NotImplementedError

    def is_writable(self, place) -> bool:
        return True

    def is_private(self, place) -> bool:
        return True

    def can_see(self, place, actor_id) -> bool:
        return True

    def can_manage(self, place, actor_id) -> bool:
        raise NotImplementedError

    def member_ids(self, place, user_ids) -> set[str]:
        raise NotImplementedError

    def protected_ids(self, place) -> set[str]:
        """People a link never removes (owners)."""
        return set()

    def left_ids(self, place, user_ids) -> set[str]:
        """People who have a REMOVED row in the place (they left or were taken out on purpose): a
        link never brings them back. Places that delete the row on removal have none."""
        return set()

    def add(self, place, user_ids, role, link_id, revive=False) -> list:
        raise NotImplementedError

    def remove(self, place, user_ids) -> list:
        raise NotImplementedError

    def name(self, place) -> str:
        return ""

    def canonical_id(self, place) -> str:
        """The place's id in one standard form: what a link stores and every lookup compares."""
        raise NotImplementedError

    def normalize_role(self, role):
        role = self.default_role if role in (None, "") else str(role)
        return role if role in self.roles else None


class ProjectPlace(Place):
    target_type = MentionGroupLink.PROJECT
    roles = ("editor", "viewer")
    default_role = "viewer"

    def load(self):
        pk = _int(self.target_id)
        if pk is None:
            return None
        return ProjectMaster.objects.filter(
            project_id=pk, team_id=self.team_id, is_deleted=False
        ).first()

    def is_writable(self, place):
        return place.archived_at is None

    def is_private(self, place):
        return bool(place.is_private)

    def can_see(self, place, actor_id):
        # A private place is seen by its members only (its roster is not public either).
        if not place.is_private:
            return True
        return (
            str(place.owner_id) == str(actor_id)
            or ProjectMembers.objects.filter(
                project_id=place.project_id, attendee_id=actor_id
            ).exists()
        )

    def can_manage(self, place, actor_id):
        return can_manage(resolve_project_role(place, actor_id))

    def member_ids(self, place, user_ids):
        ids = {
            str(u)
            for u in ProjectMembers.objects.filter(
                project_id=place.project_id, attendee_id__in=list(user_ids)
            ).values_list("attendee_id", flat=True)
        }
        if place.owner_id and str(place.owner_id) in {str(u) for u in user_ids}:
            ids.add(str(place.owner_id))
        return ids

    def protected_ids(self, place):
        return {str(place.owner_id)} if place.owner_id else set()

    def add(self, place, user_ids, role, link_id, revive=False):
        from origin.services import change_feed

        added = []
        for uid in user_ids:
            try:
                # One create per person inside a savepoint, so the post_save receivers run as for
                # a hand invite (project chat mirror, cache, note roles, search ACL dirty).
                with transaction.atomic():
                    ProjectMembers.objects.create(
                        team_id=place.team_id,
                        project_id=place.project_id,
                        attendee_id=uid,
                        member_role=role,
                    )
                added.append(uid)
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).exception(
                    "group link add failed project=%s", place.project_id
                )
                continue
            record_security_event(
                SecurityAction.MEMBER_ADDED,
                team_id=place.team_id,
                target_type="user",
                target_id=uid,
                target_label=user_label(uid),
                metadata={
                    "project_id": place.project_id,
                    "project": place.project_name,
                    "via": "group_link",
                    "link_id": link_id,
                },
            )
        if added:
            change_feed.bump_team(place.team_id)
        return added

    def remove(self, place, user_ids):
        from origin.services import change_feed
        from origin.services.member_removal import clean_up_after_removal
        from origin.services.project_manage import project_chats
        from origin.services.realtime_push import push_membership_removed

        removed = []
        pm_channels = project_chats(place.project_id)
        for uid in user_ids:
            if str(uid) in self.protected_ids(place):
                continue
            row = ProjectMembers.objects.filter(
                project_id=place.project_id, attendee_id=uid
            ).first()
            if row is None:
                continue
            with transaction.atomic():
                row.delete()
                clean_up_after_removal(
                    place.team_id, uid, project_id=place.project_id, unassign=False
                )
            push_membership_removed(
                user_id=uid,
                team_id=place.team_id,
                scope="project",
                project_ids=[place.project_id],
                channels=pm_channels,
            )
            record_security_event(
                SecurityAction.MEMBER_REMOVED,
                team_id=place.team_id,
                target_type="user",
                target_id=uid,
                target_label=user_label(uid),
                metadata={
                    "via": "group_link",
                    "scope": "project",
                    "project_id": place.project_id,
                    "project": place.project_name,
                },
            )
            removed.append(uid)
        # Once for all of them: they wait for LiveKit together.
        huddles.after_access_lost(removed)
        if removed:
            change_feed.bump_team(place.team_id)
        return removed

    def name(self, place):
        return place.project_name

    def canonical_id(self, place):
        return str(place.project_id)


class ChannelPlace(Place):
    """A group chat (kind GM) only. Host-team people only: never `add_external_participants`."""

    target_type = MentionGroupLink.CHANNEL
    roles = ("member",)
    default_role = "member"

    def load(self):
        pk = _uuid(self.target_id)
        if pk is None:
            return None
        return Channel.objects.filter(
            id=pk, team_id=self.team_id, kind=ChannelKind.GM, is_deleted=False
        ).first()

    def is_private(self, place):
        return bool(place.is_private)

    def is_writable(self, place):
        return place.archived_at is None

    def can_see(self, place, actor_id):
        if not place.is_private:
            return True
        return ChannelMember.objects.filter(
            channel=place, user_id=actor_id, is_deleted=False
        ).exists()

    def can_manage(self, place, actor_id):
        return can_manage(resolve_gm_role(place, actor_id))

    def member_ids(self, place, user_ids):
        return {
            str(u)
            for u in ChannelMember.objects.filter(
                channel=place, user_id__in=list(user_ids), is_deleted=False
            ).values_list("user_id", flat=True)
        }

    def left_ids(self, place, user_ids):
        return {
            str(u)
            for u in ChannelMember.objects.filter(
                channel=place, user_id__in=list(user_ids), is_deleted=True
            ).values_list("user_id", flat=True)
        }

    def protected_ids(self, place):
        ids = {str(place.owner_id)} if place.owner_id else set()
        ids |= {
            str(u)
            for u in ChannelMember.objects.filter(
                channel=place, role="owner", is_deleted=False
            ).values_list("user_id", flat=True)
        }
        return ids

    def add(self, place, user_ids, role, link_id, revive=False):
        from origin.services.realtime_push import push_channel_appeared

        added = []
        for uid in user_ids:
            try:
                with transaction.atomic():
                    row, created = ChannelMember.objects.get_or_create(
                        channel=place, user_id=uid, defaults={"role": "member"}
                    )
                    if not created:
                        # Already in: never change an existing row. A removed row is revived
                        # only when `revive` (a person rejoining the group); at link creation the
                        # caller has already filtered out whoever left, see `left_ids`.
                        if not (revive and row.is_deleted):
                            continue
                        row.is_deleted = False
                        row.role = "member"
                        row.save(update_fields=["is_deleted", "role", "ts_updated_at"])
                added.append(uid)
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).exception("group link add failed channel=%s", place.pk)
        if added:
            push_channel_appeared(
                user_ids=added, team_id=place.team_id, channel_id=place.id, kind=place.kind
            )
        return added

    def remove(self, place, user_ids):
        from origin.services.chat_note_access import revoke_membership_roles
        from origin.services.member_removal import withdraw_group_join_requests
        from origin.services.realtime_push import push_membership_removed

        protected = self.protected_ids(place)
        removed = []
        for uid in user_ids:
            if str(uid) in protected:
                continue
            member = ChannelMember.objects.filter(
                channel=place, user_id=uid, is_deleted=False
            ).first()
            if member is None:
                continue
            with transaction.atomic():
                # Their pending request for this chat closes too, first (the request's lock).
                withdraw_group_join_requests(place.team_id, uid, place.id)
                member.is_deleted = True
                member.save(update_fields=["is_deleted", "ts_updated_at"])
            revoke_membership_roles(user_id=uid, channel_id=place.id, joined_at=member.ts_joined_at)
            push_membership_removed(
                user_id=uid,
                team_id=place.team_id,
                scope="channel",
                channels=[(int(place.kind), str(place.id))],
            )
            removed.append(uid)
        # Once for all of them: they wait for LiveKit together.
        huddles.after_access_lost(removed)
        if removed:
            # A queryset write would need this by hand; `save` has its receivers, this is cheap.
            mark_channels_dirty([place.id])
        return removed

    def name(self, place):
        return place.title or ""

    def canonical_id(self, place):
        return str(place.id)


class NotePlace(Place):
    target_type = MentionGroupLink.PERSONAL_NOTE
    roles = (str(ROLE_EDITOR), str(ROLE_VIEWER))
    default_role = str(ROLE_VIEWER)

    NOTE_TYPE = 1

    def load(self):
        pk = _int(self.target_id)
        if pk is None:
            return None
        return PersonalNoteMaster.objects.filter(note_id=pk, team_id=self.team_id).first()

    def can_see(self, place, actor_id):
        return (
            str(place.owner_id) == str(actor_id)
            or NotePermissionMaster.objects.filter(
                user_id=actor_id, note_type=self.NOTE_TYPE, note_id=place.note_id
            ).exists()
        )

    def can_manage(self, place, actor_id):
        # Only the note's explicit Owner shares it today (`note_sharing.share_note`).
        return NotePermissionMaster.objects.filter(
            user_id=actor_id,
            note_type=self.NOTE_TYPE,
            note_id=place.note_id,
            role_id=ROLE_OWNER,
        ).exists()

    def member_ids(self, place, user_ids):
        ids = {
            str(u)
            for u in NotePermissionMaster.objects.filter(
                user_id__in=list(user_ids), note_type=self.NOTE_TYPE, note_id=place.note_id
            ).values_list("user_id", flat=True)
        }
        if place.owner_id and str(place.owner_id) in {str(u) for u in user_ids}:
            ids.add(str(place.owner_id))
        return ids

    def protected_ids(self, place):
        ids = {str(place.owner_id)} if place.owner_id else set()
        ids |= {
            str(u)
            for u in NotePermissionMaster.objects.filter(
                note_type=self.NOTE_TYPE, note_id=place.note_id, role_id=ROLE_OWNER
            ).values_list("user_id", flat=True)
        }
        return ids

    def add(self, place, user_ids, role, link_id, revive=False):
        added = []
        with transaction.atomic():
            for uid in user_ids:
                _, created = NotePermissionMaster.objects.get_or_create(
                    user_id=uid,
                    note_type=self.NOTE_TYPE,
                    note_id=place.note_id,
                    defaults={"team_id": place.team_id, "role_id": int(role)},
                )
                if created:
                    added.append(uid)
        return added

    def remove(self, place, user_ids):
        from origin.search_engine.purge import purge_note

        protected = self.protected_ids(place)
        gone = [u for u in user_ids if str(u) not in protected]
        if not gone:
            return []
        deleted, _ = NotePermissionMaster.objects.filter(
            user_id__in=gone, note_type=self.NOTE_TYPE, note_id=place.note_id
        ).delete()
        if deleted:
            # Narrowing: purge now so the note is not findable by someone who lost it.
            purge_note("personal", place.note_id)
        return gone if deleted else []

    def name(self, place):
        return place.title

    def canonical_id(self, place):
        return str(place.note_id)


class FolderPlace(Place):
    target_type = MentionGroupLink.TEAM_FOLDER
    roles = (str(ROLE_EDITOR), str(ROLE_VIEWER))
    default_role = str(ROLE_VIEWER)

    def load(self):
        pk = _int(self.target_id)
        if pk is None:
            return None
        return PersonalNoteFolder.objects.filter(
            folder_id=pk, team_id=self.team_id, scope=PersonalNoteFolder.SCOPE_TEAM
        ).first()

    def is_private(self, place):
        from origin.services.mention_group_access import private_target_keys

        link = MentionGroupLink(
            team_id=self.team_id, target_type=self.target_type, target_id=self.target_id
        )
        return bool(private_target_keys([link]))

    def can_see(self, place, actor_id):
        from origin.views.utils.note_folder_role import get_folder_role

        return get_folder_role(actor_id, place.folder_id, self.team_id) is not None

    def can_manage(self, place, actor_id):
        from origin.views.utils.note_folder_role import get_folder_role

        role = get_folder_role(actor_id, place.folder_id, self.team_id)
        return role is not None and role <= ROLE_EDITOR

    def member_ids(self, place, user_ids):
        from origin.views.utils.note_folder_role import team_folder_reader_user_ids

        wanted = {str(u) for u in user_ids}
        ids = {
            str(u)
            for u in NoteFolderPermission.objects.filter(
                folder=place, user_id__in=list(wanted)
            ).values_list("user_id", flat=True)
        }
        if place.owner_id and str(place.owner_id) in wanted:
            ids.add(str(place.owner_id))
        # Anyone who can already open the folder (inherited, or a public folder) counts as in: an
        # explicit Viewer row would otherwise LOWER their role, the nearest explicit grant winning.
        ids |= {str(u) for u in team_folder_reader_user_ids(place.folder_id)} & wanted
        return ids

    def protected_ids(self, place):
        ids = {str(place.owner_id)} if place.owner_id else set()
        ids |= {
            str(u)
            for u in NoteFolderPermission.objects.filter(
                folder=place, role_id=ROLE_OWNER
            ).values_list("user_id", flat=True)
        }
        return ids

    def add(self, place, user_ids, role, link_id, revive=False):
        from django.utils import timezone

        added = []
        with transaction.atomic():
            for uid in user_ids:
                _, created = NoteFolderPermission.objects.get_or_create(
                    folder=place,
                    user_id=uid,
                    defaults={
                        "team_id": place.team_id,
                        "role_id": int(role),
                        "via_group_type": "group_link",
                        "via_group_id": str(link_id),
                        "granted_by_id": None,
                    },
                )
                if created:
                    added.append(uid)
            if added:
                # Widens the reindex window, as a hand grant does.
                PersonalNoteFolder.objects.filter(folder_id=place.folder_id).update(
                    ts_updated_at=timezone.now()
                )
        return added

    def remove(self, place, user_ids):
        from origin.views.utils.note_acl_resync import resync_folder_subtree

        protected = self.protected_ids(place)
        gone = [u for u in user_ids if str(u) not in protected]
        if not gone:
            return []
        deleted, _ = NoteFolderPermission.objects.filter(folder=place, user_id__in=gone).delete()
        if deleted:
            resync_folder_subtree(place.folder_id, place.team_id)
        return gone if deleted else []

    def name(self, place):
        return place.name

    def canonical_id(self, place):
        return str(place.folder_id)


ADAPTERS = {
    MentionGroupLink.PROJECT: ProjectPlace,
    MentionGroupLink.CHANNEL: ChannelPlace,
    MentionGroupLink.PERSONAL_NOTE: NotePlace,
    MentionGroupLink.TEAM_FOLDER: FolderPlace,
}


def adapter_for(target_type, target_id, team_id) -> Place | None:
    cls = ADAPTERS.get(target_type)
    return cls(target_id, team_id) if cls else None
