"""Mention group links and the sync service (MIP-2939, PR 2): the link API, the four place
adapters, join/leave sync, provenance holds, the switch."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.chat.auto_join_models import ChannelAutoJoin
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupLinkHold,
    MentionGroupMaster,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission, NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.models import SearchAclDirty
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

LINKS = "/api/v2/mention-group/links/"
PREVIEW = "/api/v2/mention-group/preview/"
MEMBERS = "/api/v2/mention-group/members/"
GROUPS = "/api/v2/mention-group/"


def mk(name, team=None, role="viewer"):
    u = User.objects.create_user(username=name, email=f"{name}@example.com", password="pw")
    if team is not None:
        TeamMembers.objects.create(team=team, attendee=u, member_role=role)
    return u


class LinkBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.owner = mk("lkowner", self.team, "editor")  # manages places and the group
        self.a = mk("lka", self.team)
        self.b = mk("lkb", self.team)
        self.c = mk("lkc", self.team)
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=self.group, user=self.owner, role="owner")
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Secret", owner=self.owner, is_private=True
        )
        ProjectMembers.objects.create(
            project=self.project, attendee=self.owner, member_role="editor"
        )

    def join(self, *users):
        for u in users:
            MentionGroupMembers.objects.create(team=self.team, group=self.group, user=u)

    def link(self, actor=None, target_type="project", target_id=None, role=None, group=None):
        self.authenticate(actor or self.owner)
        body = {
            "group_id": (group or self.group).group_id,
            "target_type": target_type,
            "target_id": str(target_id if target_id is not None else self.project.project_id),
        }
        if role is not None:
            body["role"] = role
        return self.client.post(LINKS, body, format="json")

    def add_member(self, actor, user, group=None):
        self.authenticate(actor)
        return self.client.post(
            MEMBERS,
            {"group_id": (group or self.group).group_id, "user_ids": [str(user.id)]},
            format="json",
        )

    def remove_member(self, actor, user, group=None):
        self.authenticate(actor)
        return self.client.delete(
            MEMBERS,
            {"group_id": (group or self.group).group_id, "user_id": str(user.id)},
            format="json",
        )

    def in_project(self, user):
        return ProjectMembers.objects.filter(project=self.project, attendee=user).exists()


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class ProjectSyncTests(LinkBase):
    def test_link_adds_members_with_role_and_holds(self):
        self.join(self.a, self.b)
        res = self.link(role="editor")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["added"], 2)
        for u in (self.a, self.b):
            self.assertEqual(
                ProjectMembers.objects.get(project=self.project, attendee=u).member_role, "editor"
            )
        self.assertEqual(MentionGroupLinkHold.objects.filter(kept_by_hand=False).count(), 2)

    def test_join_adds_and_leave_removes_only_group_only_access(self):
        self.link()
        self.assertEqual(self.add_member(self.owner, self.a).status_code, 201)
        self.assertTrue(self.in_project(self.a))
        self.assertEqual(self.remove_member(self.owner, self.a).status_code, 200)
        self.assertFalse(self.in_project(self.a))

    def test_already_in_person_stays_when_they_leave(self):
        ProjectMembers.objects.create(project=self.project, attendee=self.a, member_role="editor")
        self.join(self.a)
        res = self.link()
        self.assertEqual(res.data["alreadyIn"], 1)
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertTrue(hold.kept_by_hand)
        # the existing row keeps its role
        self.assertEqual(
            ProjectMembers.objects.get(project=self.project, attendee=self.a).member_role, "editor"
        )
        self.remove_member(self.owner, self.a)
        self.assertTrue(self.in_project(self.a))

    def test_two_holds_stay_until_both_released(self):
        g2 = MentionGroupMaster.objects.create(
            team=self.team, group_name="eng", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=g2, user=self.owner, role="owner")
        self.join(self.a)
        MentionGroupMembers.objects.create(team=self.team, group=g2, user=self.a)
        self.link()
        self.link(group=g2)
        self.assertEqual(MentionGroupLinkHold.objects.filter(user=self.a).count(), 2)
        self.remove_member(self.owner, self.a)
        self.assertTrue(self.in_project(self.a))
        self.remove_member(self.owner, self.a, group=g2)
        self.assertFalse(self.in_project(self.a))

    def test_excluded_is_never_re_added(self):
        from origin.services import group_links

        self.join(self.a)
        self.link()
        ProjectMembers.objects.filter(project=self.project, attendee=self.a).delete()
        group_links.mark_excluded("project", self.project.project_id, self.a.id)
        # another member joining triggers the sync for the link; `a` is not put back
        self.add_member(self.owner, self.b)
        self.assertFalse(self.in_project(self.a))
        self.assertTrue(self.in_project(self.b))
        # a hand invite clears it
        group_links.mark_by_hand("project", self.project.project_id, self.a.id)
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertTrue(hold.kept_by_hand)
        self.assertFalse(hold.excluded)

    def test_guests_other_teams_and_the_owner_are_never_touched(self):
        guest = mk("lkguest", self.team, "guest")
        outsider = mk("lkout")
        other_team = TeamMaster.objects.create(
            team_name="Elsewhere", team_email="e@example.com", owner=outsider
        )
        TeamMembers.objects.create(team=other_team, attendee=outsider)
        self.join(guest, self.a)
        # members of another team cannot even be put into the group; a stale row is ignored
        MentionGroupMembers.objects.create(team=self.team, group=self.group, user=outsider)
        self.link()
        self.assertFalse(self.in_project(guest))
        self.assertFalse(self.in_project(outsider))
        self.assertTrue(self.in_project(self.a))
        # the project owner leaving the group is never removed
        self.join(self.owner)
        self.remove_member(self.owner, self.owner)
        self.assertTrue(self.in_project(self.owner))

    def test_acl_dirty_marked_as_for_a_hand_invite(self):
        self.join(self.a)
        SearchAclDirty.objects.all().delete()
        self.link()
        self.assertTrue(SearchAclDirty.objects.exists())

    def test_unlink_keep_and_remove(self):
        self.join(self.a, self.b)
        ProjectMembers.objects.create(project=self.project, attendee=self.c, member_role="viewer")
        self.join(self.c)
        link_id = self.link().data["link"]["linkId"]
        self.authenticate(self.owner)
        res = self.client.delete(LINKS, {"link_id": link_id, "keep_people": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(self.in_project(self.a) and self.in_project(self.b))
        self.assertFalse(MentionGroupLink.objects.exists())
        self.assertFalse(MentionGroupLinkHold.objects.exists())
        # again, removing this time
        ProjectMembers.objects.filter(attendee__in=[self.a, self.b]).delete()
        link_id = self.link().data["link"]["linkId"]
        res = self.client.delete(LINKS, {"link_id": link_id, "keep_people": False}, format="json")
        self.assertEqual(res.data["removed"], 2)
        self.assertFalse(self.in_project(self.a) or self.in_project(self.b))
        self.assertTrue(self.in_project(self.c))  # was in before: stays
        self.assertTrue(self.in_project(self.owner))

    def test_group_delete_keep_or_remove(self):
        self.join(self.a)
        self.link()
        self.authenticate(self.owner)
        res = self.client.delete(
            GROUPS, {"group_id": self.group.group_id, "keep_people": False}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(self.in_project(self.a))
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_group_delete_keep_people_default(self):
        self.join(self.a)
        self.link()
        self.authenticate(self.owner)
        self.client.delete(GROUPS, {"group_id": self.group.group_id}, format="json")
        self.assertTrue(self.in_project(self.a))
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_two_hundred_people_in_bounded_queries(self):
        users = [mk(f"bulk{i}", self.team) for i in range(200)]
        MentionGroupMembers.objects.bulk_create(
            [MentionGroupMembers(team=self.team, group=self.group, user=u) for u in users]
        )
        self.authenticate(self.owner)
        with CaptureQueriesContext(connection) as ctx:
            res = self.link()
        self.assertEqual(res.data["added"], 200)
        # Each person is created through the model so the receivers run as for a hand invite
        # (about 22 queries each). A bulk path with explicit receiver calls is a follow-up.
        self.assertLess(len(ctx), 200 * 25, len(ctx))
        # one person added to a group with 10 links stays small
        for i in range(9):
            p = ProjectMaster.objects.create(
                team=self.team, project_name=f"P{i}", owner=self.owner, is_private=True
            )
            ProjectMembers.objects.create(project=p, attendee=self.owner, member_role="editor")
            self.link(target_id=p.project_id)
        late = mk("late", self.team)
        with CaptureQueriesContext(connection) as ctx:
            self.add_member(self.owner, late)
        self.assertLess(len(ctx), 40 * 10, len(ctx))
        self.assertEqual(ProjectMembers.objects.filter(attendee=late).count(), 10)


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class LinkApiRulesTests(LinkBase):
    def test_non_manager_cannot_link(self):
        ProjectMembers.objects.create(project=self.project, attendee=self.a, member_role="viewer")
        res = self.link(actor=self.a)
        self.assertEqual(res.status_code, 403)
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_hidden_project_is_404_for_a_non_member(self):
        self.project.is_hidden = True
        self.project.save()
        self.assertEqual(self.link(actor=self.a).status_code, 404)

    def test_cross_team_group_and_place_are_404(self):
        outsider = mk("lkout2")
        other_team = TeamMaster.objects.create(
            team_name="Else", team_email="x@example.com", owner=outsider
        )
        TeamMembers.objects.create(team=other_team, attendee=outsider)
        foreign = ProjectMaster.objects.create(team=other_team, project_name="F", owner=outsider)
        ProjectMembers.objects.create(project=foreign, attendee=outsider, member_role="editor")
        # my group, their project
        self.assertEqual(self.link(actor=self.owner, target_id=foreign.project_id).status_code, 404)
        # their group id for the outsider
        self.assertEqual(self.link(actor=outsider, target_id=foreign.project_id).status_code, 404)

    def test_guest_cannot_use_the_endpoints(self):
        guest = mk("lkguest2", self.team, "guest")
        self.assertEqual(self.link(actor=guest).status_code, 404)

    def test_duplicate_limits_and_bad_role(self):
        self.assertEqual(self.link().status_code, 201)
        self.assertEqual(self.link().status_code, 409)
        self.assertEqual(self.link(role="owner").status_code, 400)

    def test_place_limit(self):
        for i in range(20):
            g = MentionGroupMaster.objects.create(
                team=self.team, group_name=f"g{i}", created_by=self.owner
            )
            MentionGroupLink.objects.create(
                team=self.team,
                group=g,
                target_type="project",
                target_id=str(self.project.project_id),
                role="viewer",
            )
        self.assertEqual(self.link().status_code, 400)

    def test_archived_project_refuses(self):
        from django.utils import timezone

        self.project.archived_at = timezone.now()
        self.project.save()
        self.assertEqual(self.link().status_code, 409)

    def test_delete_link_by_place_manager_or_group_owner_only(self):
        link_id = self.link().data["link"]["linkId"]
        self.authenticate(self.a)
        res = self.client.delete(LINKS, {"link_id": link_id}, format="json")
        self.assertEqual(res.status_code, 404)
        self.assertTrue(MentionGroupLink.objects.exists())
        # an editor of the place who is not in the group's roles may unlink
        ed = mk("lked", self.team)
        ProjectMembers.objects.create(project=self.project, attendee=ed, member_role="editor")
        self.authenticate(ed)
        res = self.client.delete(LINKS, {"link_id": link_id}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_list_for_place_and_group_and_hidden(self):
        self.join(self.a)
        self.link()
        ProjectMembers.objects.filter(attendee=self.a).update(member_role="viewer")
        self.authenticate(self.owner)
        res = self.client.get(
            LINKS,
            {
                "team_id": str(self.team.team_id),
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["links"][0]["groupName"], "design")
        member = res.data["members"][0]
        self.assertEqual(member["userId"], str(self.a.id))
        self.assertEqual(member["via"][0]["groupName"], "design")
        self.assertFalse(member["alsoByHand"])
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        self.assertEqual(res.data["links"][0]["placeName"], "Secret")
        # a hidden place the group owner is not in shows as hidden, no name or id
        MentionGroupRole.objects.create(group=self.group, user=self.b, role="owner")
        self.project.is_hidden = True
        self.project.save()
        self.authenticate(self.b)
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        self.assertEqual(list(res.data["links"][0].keys()), ["linkId", "hidden"])
        # and the place list is 404 for them
        res = self.client.get(
            LINKS,
            {
                "team_id": str(self.team.team_id),
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
        )
        self.assertEqual(res.status_code, 404)
        # plain member cannot see the group's links
        self.authenticate(self.c)
        self.assertEqual(self.client.get(LINKS, {"group_id": self.group.group_id}).status_code, 403)

    def test_preview(self):
        ProjectMembers.objects.create(project=self.project, attendee=self.a, member_role="viewer")
        self.join(self.a, self.b, self.c, mk("lkguest3", self.team, "guest"))
        self.authenticate(self.owner)
        res = self.client.post(
            PREVIEW,
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual((res.data["eligible"], res.data["alreadyIn"]), (3, 1))
        self.assertEqual(len(res.data["sample"]), 2)

    def test_member_add_still_locked_after_link_to_private_place(self):
        self.link()
        res = self.add_member(self.a, self.b)
        self.assertEqual(res.status_code, 403)


class SwitchOffLinkTests(LinkBase):
    def test_everything_404_and_hooks_do_nothing(self):
        self.join(self.a)
        self.assertEqual(self.link().status_code, 404)
        self.authenticate(self.owner)
        self.assertEqual(
            self.client.post(PREVIEW, {"group_id": self.group.group_id}, format="json").status_code,
            404,
        )
        self.assertEqual(self.client.get(LINKS, {"group_id": self.group.group_id}).status_code, 404)
        # a stray link row (e.g. left from a trial) is ignored by the hooks while off
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        self.add_member(self.owner, self.b)
        self.assertFalse(self.in_project(self.b))
        self.remove_member(self.owner, self.a)
        self.assertTrue(MentionGroupLink.objects.exists())


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class OtherPlacesTests(LinkBase):
    def test_group_chat(self):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="Crew", is_private=True
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        # a department rule for the same group is replaced by the link
        ChannelAutoJoin.objects.create(team=self.team, channel=chat, mention_group=self.group)
        self.join(self.a)
        res = self.link(target_type="channel", target_id=chat.id)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(ChannelAutoJoin.objects.filter(channel=chat).exists())
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).role == "member")
        SearchAclDirty.objects.all().delete()
        self.remove_member(self.owner, self.a)
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)
        self.assertTrue(SearchAclDirty.objects.exists())
        # rejoining the group brings them back (not excluded: they did not leave by hand)
        self.add_member(self.owner, self.a)
        self.assertFalse(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)

    def test_team_default_chat_rule_untouched_and_dm_refused(self):
        general = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="general"
        )
        ChannelMember.objects.create(channel=general, user=self.owner, role="owner")
        ChannelAutoJoin.objects.create(team=self.team, channel=general, mention_group=None)
        self.assertEqual(self.link(target_type="channel", target_id=general.id).status_code, 201)
        self.assertTrue(ChannelAutoJoin.objects.filter(channel=general).exists())
        mdm = Channel.objects.create(
            team=self.team, kind=ChannelKind.MDM, owner=self.owner, title="m"
        )
        ChannelMember.objects.create(channel=mdm, user=self.owner, role="owner")
        self.assertEqual(self.link(target_type="channel", target_id=mdm.id).status_code, 404)

    def test_personal_note(self):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.owner, title="N")
        NotePermissionMaster.objects.create(
            user=self.owner, team=self.team, note_type=1, note_id=note.note_id, role_id=1
        )
        self.join(self.a)
        res = self.link(target_type="personal_note", target_id=note.note_id, role="2")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            NotePermissionMaster.objects.get(
                user=self.a, note_type=1, note_id=note.note_id
            ).role_id,
            2,
        )
        # only the note's owner links
        NotePermissionMaster.objects.create(
            user=self.b, team=self.team, note_type=1, note_id=note.note_id, role_id=2
        )
        self.assertEqual(
            self.link(
                actor=self.b, target_type="personal_note", target_id=note.note_id, group=self.group
            ).status_code,
            403,
        )
        self.remove_member(self.owner, self.a)
        self.assertFalse(
            NotePermissionMaster.objects.filter(
                user=self.a, note_type=1, note_id=note.note_id
            ).exists()
        )
        self.assertTrue(
            NotePermissionMaster.objects.filter(
                user=self.owner, note_type=1, note_id=note.note_id
            ).exists()
        )

    def test_team_folder(self):
        folder = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.owner, name="F", scope="team", visibility="private"
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=folder, user=self.owner, role_id=1
        )
        self.join(self.a)
        res = self.link(target_type="team_folder", target_id=folder.folder_id)
        self.assertEqual(res.status_code, 201, res.data)
        perm = NoteFolderPermission.objects.get(folder=folder, user=self.a)
        self.assertEqual((perm.role_id, perm.via_group_type), (3, "group_link"))
        self.remove_member(self.owner, self.a)
        self.assertFalse(NoteFolderPermission.objects.filter(folder=folder, user=self.a).exists())
        self.assertTrue(
            NoteFolderPermission.objects.filter(folder=folder, user=self.owner).exists()
        )


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class ReconcileTests(LinkBase):
    def test_reconcile_reports_and_repairs(self):
        from origin.services import group_links

        self.join(self.a)
        link = MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        dry = group_links.reconcile_link(link)
        self.assertEqual(dry["missing"], 1)
        self.assertFalse(self.in_project(self.a))
        group_links.reconcile_link(link, apply=True)
        self.assertTrue(self.in_project(self.a))
        self.assertEqual(group_links.reconcile_link(link)["missing"], 0)


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class ReviewFixTests(LinkBase):
    def test_target_id_is_stored_canonically_and_duplicates_are_refused(self):
        self.join(self.a)
        pub = ProjectMaster.objects.create(
            team=self.team, project_name="Pub", owner=self.owner, is_private=False
        )
        ProjectMembers.objects.create(project=pub, attendee=self.owner, member_role="editor")
        res = self.link(target_id=f"0{pub.project_id}")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["link"]["targetId"], str(pub.project_id))
        self.assertEqual(self.link(target_id=str(pub.project_id)).status_code, 409)
        # the group list (lock computation) still works for a public place
        self.authenticate(self.owner)
        self.assertEqual(
            self.client.get(GROUPS, {"team_id": str(self.team.team_id)}).status_code, 200
        )

    def test_excluded_blocks_the_re_add_by_another_link_and_survives_leaving_the_group(self):
        from origin.services import group_links

        g2 = MentionGroupMaster.objects.create(
            team=self.team, group_name="eng", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=g2, user=self.owner, role="owner")
        self.join(self.a)
        self.link()
        ProjectMembers.objects.filter(project=self.project, attendee=self.a).delete()
        group_links.mark_excluded("project", self.project.project_id, self.a.id)
        # leaving and rejoining the group does not bring them back
        self.remove_member(self.owner, self.a)
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).excluded)
        self.add_member(self.owner, self.a)
        self.assertFalse(self.in_project(self.a))
        # another group linked to the same place does not put them back either
        MentionGroupMembers.objects.create(team=self.team, group=g2, user=self.a)
        self.link(group=g2)
        self.assertFalse(self.in_project(self.a))
        self.assertTrue(
            MentionGroupLinkHold.objects.filter(link__group=g2, user=self.a, excluded=True).exists()
        )

    def test_archived_place_keeps_the_hold_so_a_later_reconcile_can_remove(self):
        from django.utils import timezone

        from origin.services import group_links

        self.join(self.a)
        link_id = self.link().data["link"]["linkId"]
        self.project.archived_at = timezone.now()
        self.project.save()
        self.remove_member(self.owner, self.a)
        self.assertTrue(self.in_project(self.a))  # not removed while archived
        self.assertTrue(MentionGroupLinkHold.objects.filter(user=self.a).exists())
        self.project.archived_at = None
        self.project.save()
        res = group_links.reconcile_link(MentionGroupLink.objects.get(pk=link_id), apply=True)
        self.assertEqual(res["orphans"], 1)
        self.assertFalse(self.in_project(self.a))
        # unlink with removal is refused while archived
        self.add_member(self.owner, self.b)
        self.project.archived_at = timezone.now()
        self.project.save()
        self.authenticate(self.owner)
        res = self.client.delete(LINKS, {"link_id": link_id, "keep_people": False}, format="json")
        self.assertEqual(res.status_code, 409)

    def test_private_project_roster_and_preview_hidden_from_non_members(self):
        self.join(self.a)
        self.link()
        self.authenticate(self.b)  # team member, not in the private project
        res = self.client.get(
            LINKS,
            {
                "team_id": str(self.team.team_id),
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
        )
        self.assertEqual(res.status_code, 404)
        res = self.client.post(
            PREVIEW,
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 404)

    def test_group_chat_archived_is_skipped(self):
        from django.utils import timezone

        chat = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            owner=self.owner,
            title="C",
            is_private=True,
            archived_at=timezone.now(),
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        self.assertEqual(self.link(target_type="channel", target_id=chat.id).status_code, 409)

    def test_chat_role_is_never_overwritten(self):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="C", is_private=True
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        ChannelMember.objects.create(channel=chat, user=self.a, role="admin")
        self.join(self.a)
        self.link(target_type="channel", target_id=chat.id)
        self.assertEqual(ChannelMember.objects.get(channel=chat, user=self.a).role, "admin")

    def test_folder_link_does_not_lower_an_inherited_role(self):
        public = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.owner, name="Pub", scope="team", visibility="public"
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=public, user=self.owner, role_id=1
        )
        child = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.owner,
            name="Child",
            scope="team",
            parent_folder_id=public.folder_id,
        )
        self.join(self.a)
        res = self.link(target_type="team_folder", target_id=child.folder_id)
        self.assertEqual(res.status_code, 201, res.data)
        # a is a team member of a public folder tree: already reads it, so no explicit row
        self.assertFalse(NoteFolderPermission.objects.filter(folder=child, user=self.a).exists())


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class RemovedRowAndFailedUnlinkTests(LinkBase):
    """MIP-2950: a link never revives a removed chat row; an unlink that cannot remove everyone
    changes nothing."""

    def _chat(self):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="Crew", is_private=True
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        return chat

    def test_link_does_not_revive_a_person_who_left_the_chat(self):
        chat = self._chat()
        ChannelMember.objects.create(channel=chat, user=self.a, role="member", is_deleted=True)
        self.join(self.a, self.b)
        res = self.link(target_type="channel", target_id=chat.id)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["added"], 1)  # only b
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertTrue(hold.excluded)
        self.assertFalse(MentionGroupLinkHold.objects.get(user=self.b).excluded)
        # a later group change does not bring them back or take anything from them
        self.add_member(self.owner, self.c)
        self.remove_member(self.owner, self.b)
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)
        # leaving and rejoining the group does not revive either
        self.remove_member(self.owner, self.a)
        self.add_member(self.owner, self.a)
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)

    def test_hand_invite_revives_and_keeps_the_person(self):
        chat = self._chat()
        ChannelMember.objects.create(channel=chat, user=self.a, role="member", is_deleted=True)
        self.join(self.a)
        self.link(target_type="channel", target_id=chat.id)
        self.authenticate(self.owner)
        res = self.client.post(
            f"/api/v3/channels/{chat.id}/members/", {"user_ids": [str(self.a.id)]}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertEqual((hold.excluded, hold.kept_by_hand), (False, True))
        # leaving the group does not remove a hand-invited person (kept_by_hand)
        self.remove_member(self.owner, self.a)
        self.assertFalse(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)

    def test_failed_removal_refuses_the_whole_unlink(self):
        self.join(self.a, self.b)
        link_id = self.link().data["link"]["linkId"]
        self.assertTrue(self.in_project(self.a) and self.in_project(self.b))
        from origin.services.group_links_places import ProjectPlace

        self.authenticate(self.owner)
        with mock.patch.object(ProjectPlace, "remove", side_effect=RuntimeError("boom")):
            res = self.client.delete(
                LINKS, {"link_id": link_id, "keep_people": False}, format="json"
            )
        self.assertEqual(res.status_code, 502, res.data)
        self.assertIn("nothing changed", res.data["error"])
        self.assertTrue(MentionGroupLink.objects.filter(pk=link_id).exists())
        self.assertEqual(MentionGroupLinkHold.objects.filter(link_id=link_id).count(), 2)
        self.assertTrue(self.in_project(self.a) and self.in_project(self.b))
        # once the place works again the same call removes everyone
        res = self.client.delete(LINKS, {"link_id": link_id, "keep_people": False}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["removed"], 2)
        self.assertFalse(self.in_project(self.a) or self.in_project(self.b))

    def test_failed_removal_keeps_the_group_when_deleting_it(self):
        self.join(self.a)
        self.link()
        from origin.services.group_links_places import ProjectPlace

        self.authenticate(self.owner)
        with mock.patch.object(ProjectPlace, "remove", side_effect=RuntimeError("boom")):
            res = self.client.delete(
                GROUPS, {"group_id": self.group.group_id, "keep_people": False}, format="json"
            )
        self.assertEqual(res.status_code, 502, res.data)
        self.group.refresh_from_db()
        self.assertFalse(self.group.is_deleted)
        self.assertTrue(MentionGroupLink.objects.exists())
        self.assertTrue(self.in_project(self.a))
