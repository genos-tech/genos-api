"""Hooks of mention group links (MIP-2939, PR 3): by-hand marks, team leave, MDM expansion, the
reconcile command, and the switch off."""

from io import StringIO

from django.core.management import call_command
from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupLinkHold,
    MentionGroupMaster,
    MentionGroupMembers,
)
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission, NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.services import group_links, note_sharing, project_manage
from origin.services.team_membership import drop_in_team_access, join_team
from origin.tests.test_mention_group_links import LinkBase, mk

CHANNELS = "/api/v3/channels/"


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class ByHandMarkTests(LinkBase):
    def test_hand_invite_keeps_the_person_when_they_leave_the_group(self):
        self.join(self.a)
        self.link()
        project_manage.record_member_added(self.project, self.a.id, via="direct")
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).kept_by_hand)
        self.remove_member(self.owner, self.a)
        self.assertTrue(self.in_project(self.a))

    def test_role_changed_by_hand_is_kept(self):
        self.join(self.a)
        self.link()
        project_manage.change_member_role(self.project, self.a.id, "editor")
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).kept_by_hand)
        self.remove_member(self.owner, self.a)
        self.assertTrue(self.in_project(self.a))

    def test_hand_removal_excludes_and_a_later_invite_clears(self):
        self.join(self.a)
        self.link()
        project_manage.remove_member(
            self.project, self.a.id, actor_id=self.owner.id, unassign=False
        )
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).excluded)
        self.add_member(self.owner, self.b)  # link re-syncs; `a` stays out
        self.assertFalse(self.in_project(self.a))
        project_manage.record_member_added(self.project, self.a.id, via="direct")
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertEqual((hold.excluded, hold.kept_by_hand), (False, True))

    def test_group_chat_hand_remove_and_add(self):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="Crew", is_private=True
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        self.join(self.a, self.b)
        self.link(target_type="channel", target_id=chat.id)
        self.authenticate(self.owner)
        res = self.client.delete(f"{CHANNELS}{chat.id}/members/{self.a.id}/")
        self.assertEqual(res.status_code, 204, res.data)
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).excluded)
        self.add_member(self.owner, self.c)
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)
        res = self.client.post(
            f"{CHANNELS}{chat.id}/members/", {"user_ids": [str(self.a.id)]}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertEqual((hold.excluded, hold.kept_by_hand), (False, True))
        self.remove_member(self.owner, self.a)
        self.assertFalse(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)

    def test_note_share_and_unshare(self):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.owner, title="N")
        NotePermissionMaster.objects.create(
            user=self.owner, team=self.team, note_type=1, note_id=note.note_id, role_id=1
        )
        self.join(self.a, self.b)
        self.link(target_type="personal_note", target_id=note.note_id)
        note_sharing.share_note(
            team_id=self.team.team_id,
            granter_id=self.owner.id,
            note_type=1,
            note_id=note.note_id,
            target_user_id=self.a.id,
            role_id=2,
        )
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).kept_by_hand)
        note_sharing.unshare_note(
            granter_id=self.owner.id, note_type=1, note_id=note.note_id, target_user_id=self.b.id
        )
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.b).excluded)

    def test_folder_hand_grant_and_delete(self):
        folder = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.owner, name="F", scope="team", visibility="private"
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=folder, user=self.owner, role_id=1
        )
        self.join(self.a, self.b)
        self.link(target_type="team_folder", target_id=folder.folder_id)
        self.authenticate(self.owner)
        url = "/api/v2/note/team/folder/member/"
        res = self.client.delete(
            f"{url}?team_id={self.team.team_id}&folder_id={folder.folder_id}"
            f"&target_user_id={self.b.id}"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.b).excluded)
        res = self.client.post(
            url,
            {
                "team_id": str(self.team.team_id),
                "folder_id": folder.folder_id,
                "user_ids": [str(self.a.id)],
                "role_id": 2,
            },
            format="json",
        )
        self.assertIn(res.status_code, (200, 201), res.data)
        self.assertTrue(MentionGroupLinkHold.objects.get(user=self.a).kept_by_hand)


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class LinkRemovalWithdrawsRequestTests(LinkBase):
    """MIP-3460: a removal by the link closes the pending request for that chat."""

    def test_a_group_chat_removal_by_the_link_withdraws_the_request(self):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="Crew"
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        self.join(self.a, self.b)
        self.link(target_type="channel", target_id=chat.id)
        asked = InboxItems.objects.create(
            team=self.team,
            sender=self.a,
            receiver=self.owner,
            item_type=3,
            item_body={"title": "t", "text": "x"},
            item_optionals={"gm_id": str(chat.id)},
        )
        self.remove_member(self.owner, self.a)
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)
        asked.refresh_from_db()
        self.assertEqual(asked.request_status, "rejected")


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class TeamLeaveTests(LinkBase):
    def test_leave_drops_holds_group_rows_and_shares_and_rejoin_restores_nothing(self):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.owner, title="N")
        NotePermissionMaster.objects.create(
            user=self.owner, team=self.team, note_type=1, note_id=note.note_id, role_id=1
        )
        self.join(self.a)
        self.link()
        self.link(target_type="personal_note", target_id=note.note_id)
        self.assertTrue(self.in_project(self.a))
        TeamMembers.objects.filter(team=self.team, attendee=self.a).update(is_deleted=True)
        drop_in_team_access(self.team.team_id, self.a.id)
        self.assertFalse(self.in_project(self.a))
        self.assertFalse(
            NotePermissionMaster.objects.filter(
                user=self.a, note_id=note.note_id, note_type=1
            ).exists()
        )
        self.assertFalse(MentionGroupLinkHold.objects.filter(user=self.a).exists())
        self.assertFalse(MentionGroupMembers.objects.filter(user=self.a).exists())
        join_team(self.team.team_id, self.a.id)
        self.assertFalse(self.in_project(self.a))
        self.assertFalse(
            NotePermissionMaster.objects.filter(
                user=self.a, note_id=note.note_id, note_type=1
            ).exists()
        )

    def test_other_groups_of_other_teams_untouched(self):
        from origin.models.common.team_models import TeamMaster

        outsider = mk("lkboss")
        other = TeamMaster.objects.create(team_name="O", team_email="o@example.com", owner=outsider)
        TeamMembers.objects.create(team=other, attendee=outsider)
        TeamMembers.objects.create(team=other, attendee=self.a)
        g2 = MentionGroupMaster.objects.create(team=other, group_name="x", created_by=outsider)
        MentionGroupMembers.objects.create(team=other, group=g2, user=self.a)
        self.join(self.a)
        drop_in_team_access(self.team.team_id, self.a.id)
        self.assertTrue(MentionGroupMembers.objects.filter(group=g2, user=self.a).exists())


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class MdmExpansionTests(LinkBase):
    def create(self, **body):
        self.authenticate(self.owner)
        body.setdefault("team_id", str(self.team.team_id))
        body.setdefault("kind", int(ChannelKind.MDM))
        body.setdefault("title", "mdm")
        return self.client.post(CHANNELS, body, format="json")

    def test_group_expands_once_within_limit(self):
        self.join(self.a, self.b, self.owner, mk("lkguest4", self.team, "guest"))
        res = self.create(member_group_ids=[self.group.group_id])
        self.assertEqual(res.status_code, 201, res.data)
        chat = Channel.objects.get(kind=ChannelKind.MDM)
        ids = set(
            ChannelMember.objects.filter(channel=chat, is_deleted=False).values_list(
                "user_id", flat=True
            )
        )
        self.assertEqual(
            {str(i) for i in ids}, {str(self.owner.id), str(self.a.id), str(self.b.id)}
        )
        self.assertFalse(MentionGroupLink.objects.exists())
        self.join(self.c)  # later joiner is not added: one-time only
        self.assertEqual(ChannelMember.objects.filter(channel=chat, user=self.c).count(), 0)

    def test_over_limit_is_refused_with_the_message(self):
        users = [mk(f"mdm{i}", self.team) for i in range(14)]
        self.join(*users)
        res = self.create(member_group_ids=[self.group.group_id])
        self.assertEqual(res.status_code, 400)
        self.assertIn("@design has 14 people. A direct message holds up to 10", res.data["error"])
        self.assertFalse(Channel.objects.filter(kind=ChannelKind.MDM).exists())

    def test_other_teams_group_is_ignored(self):
        from origin.models.common.team_models import TeamMaster

        boss = mk("lkboss2")
        other = TeamMaster.objects.create(team_name="O2", team_email="o2@example.com", owner=boss)
        TeamMembers.objects.create(team=other, attendee=boss)
        g2 = MentionGroupMaster.objects.create(team=other, group_name="x", created_by=boss)
        MentionGroupMembers.objects.create(team=other, group=g2, user=boss)
        res = self.create(member_group_ids=[g2.group_id], member_user_ids=[str(self.a.id)])
        self.assertEqual(res.status_code, 201, res.data)
        chat = Channel.objects.get(kind=ChannelKind.MDM)
        self.assertFalse(ChannelMember.objects.filter(channel=chat, user=boss).exists())


class SwitchOffHookTests(LinkBase):
    def test_hooks_and_mdm_groups_do_nothing(self):
        self.join(self.a)
        hold_link = MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        MentionGroupLinkHold.objects.create(
            link=hold_link,
            user=self.a,
            target_type="project",
            target_id=str(self.project.project_id),
        )
        project_manage.record_member_added(self.project, self.a.id, via="direct")
        group_links.mark_excluded("project", self.project.project_id, self.a.id)
        hold = MentionGroupLinkHold.objects.get(user=self.a)
        self.assertEqual((hold.kept_by_hand, hold.excluded), (False, False))  # nothing is on
        drop_in_team_access(self.team.team_id, self.a.id)
        self.assertTrue(MentionGroupMembers.objects.filter(user=self.a).exists())
        self.authenticate(self.owner)
        res = self.client.post(
            CHANNELS,
            {
                "team_id": str(self.team.team_id),
                "kind": int(ChannelKind.MDM),
                "title": "m",
                "member_group_ids": [self.group.group_id],
                "member_user_ids": [str(self.b.id)],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        chat = Channel.objects.get(kind=ChannelKind.MDM)
        self.assertEqual(ChannelMember.objects.filter(channel=chat, user=self.a).count(), 0)


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class ReconcileCommandTests(LinkBase):
    def test_dry_run_counts_and_apply_repairs(self):
        self.join(self.a, self.b)
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        out = StringIO()
        call_command("reconcile_group_links", stdout=out)
        self.assertIn("1 link(s) checked; 2 missing", out.getvalue())
        self.assertNotIn(self.a.username, out.getvalue())
        self.assertFalse(self.in_project(self.a))
        call_command("reconcile_group_links", "--apply", stdout=StringIO())
        self.assertTrue(self.in_project(self.a) and self.in_project(self.b))
        out = StringIO()
        call_command("reconcile_group_links", stdout=out)
        self.assertIn("0 missing", out.getvalue())

    def test_orphan_hold_is_dropped(self):
        link = MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=self.a, member_role="viewer"
        )
        MentionGroupLinkHold.objects.create(
            link=link, user=self.a, target_type="project", target_id=str(self.project.project_id)
        )
        call_command("reconcile_group_links", "--apply", stdout=StringIO())
        self.assertFalse(self.in_project(self.a))
        self.assertFalse(MentionGroupLinkHold.objects.exists())
