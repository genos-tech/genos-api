"""A link is suspended when the person who made it can no longer make it (MIP-2975, rule 2).

Suspended: the sync stops adding people through the link, people already in stay, the place's
managers see `suspended` / `suspendedReason` and can re-confirm (becoming the creator) or unlink.
Checked where rights change (team leave, place role changes, group role change) and by the
reconcile command. Switch off: nothing happens.
"""

from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import override_settings

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.common.security_event_models import SecurityEvent
from origin.models.project.prj_models import ProjectMembers
from origin.services import group_links, project_manage
from origin.services import team_membership
from origin.tests.test_mention_group_links import LINKS, LinkBase, mk

RECONFIRM = "/api/v2/mention-group/links/reconfirm/"
TEAM_ROLE = "/api/v2/team/member-role/"


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class SuspendBase(LinkBase):
    def setUp(self):
        super().setUp()
        # `maker` manages the place (project editor) and makes the link; `owner` also manages it.
        self.maker = mk("lkmaker", self.team)
        ProjectMembers.objects.create(
            project=self.project, attendee=self.maker, member_role="editor"
        )
        MentionGroupRole.objects.create(group=self.group, user=self.maker, role="manager")
        self.join(self.a)
        res = self.link(actor=self.maker)
        self.assertEqual(res.status_code, 201, res.data)
        self.the_link = MentionGroupLink.objects.get()
        self.assertTrue(self.in_project(self.a))

    def in_project(self, user):
        return ProjectMembers.objects.filter(project=self.project, attendee=user).exists()

    def reload(self):
        self.the_link.refresh_from_db()
        return self.the_link

    def demote_maker(self):
        project_manage.change_member_role(self.project, self.maker.id, "viewer")


class SuspendTests(SuspendBase):
    def test_a_link_nobody_lost_rights_for_is_not_suspended(self):
        self.assertIsNone(self.reload().suspended_at)

    def test_demoted_creator_suspends_the_link_and_the_sync_stops(self):
        self.demote_maker()
        link = self.reload()
        self.assertIsNotNone(link.suspended_at)
        self.assertEqual(link.suspended_reason, "creator_lost_rights")
        # People already in stay; a person who joins the group later is not added.
        self.assertTrue(self.in_project(self.a))
        self.join(self.b)
        group_links.users_added_to_group(self.group, [self.b.id])
        self.assertFalse(self.in_project(self.b))

    def test_creator_removed_from_the_place_suspends_the_link(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.maker).delete()
        group_links.mark_excluded("project", self.project.project_id, self.maker.id)
        self.assertEqual(self.reload().suspended_reason, "creator_lost_rights")

    def test_creator_leaving_the_team_suspends_the_link(self):
        team_membership.remove_team_member(self.team.team_id, self.maker.id)
        link = self.reload()
        self.assertIsNotNone(link.suspended_at)
        self.assertEqual(link.suspended_reason, "creator_left_team")
        self.assertTrue(self.in_project(self.a))

    def test_another_persons_link_is_untouched(self):
        other = MentionGroupLink.objects.get(pk=self.the_link.pk)
        self.assertIsNotNone(other)
        self.link(actor=self.owner, target_type="project")  # same place, 409 duplicate
        ProjectMembers.objects.filter(project=self.project, attendee=self.a).update(
            member_role="viewer"
        )
        group_links.mark_by_hand("project", self.project.project_id, self.a.id)
        self.assertIsNone(self.reload().suspended_at)

    def test_group_role_change_runs_the_check(self):
        # Rights were lost without a hook running (a direct row change); the next hook finds it.
        ProjectMembers.objects.filter(project=self.project, attendee=self.maker).update(
            member_role="viewer"
        )
        self.authenticate(self.owner)
        res = self.client.post(
            "/api/v2/mention-group/roles/",
            {"group_id": self.group.group_id, "user_id": str(self.maker.id), "role": None},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIsNotNone(self.reload().suspended_at)

    def test_team_role_change_runs_the_check(self):
        with mock.patch.object(group_links, "creator_rights_changed") as check:
            self.authenticate(self.user)
            res = self.client.put(
                TEAM_ROLE,
                {
                    "team_id": str(self.team.team_id),
                    "user_id": str(self.maker.id),
                    "member_role": "editor",
                },
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        check.assert_called_once()

    def test_suspension_writes_an_audit_row(self):
        self.demote_maker()
        rows = SecurityEvent.objects.filter(
            team_id=self.team.team_id, metadata__change="link_suspended"
        )
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().metadata["reason"], "creator_lost_rights")

    def test_the_lock_stays_while_suspended(self):
        self.demote_maker()
        from origin.services import mention_group_access as access

        self.assertTrue(access.group_state(self.group, self.a.id)["locked"])


class SuspendVisibilityTests(SuspendBase):
    def test_place_manager_sees_the_flag_in_both_lists(self):
        self.demote_maker()
        self.authenticate(self.owner)
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        item = res.data["links"][0]
        self.assertTrue(item["suspended"])
        self.assertEqual(item["suspendedReason"], "creator_lost_rights")
        res = self.client.get(
            LINKS,
            {
                "team_id": str(self.team.team_id),
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
        )
        self.assertTrue(res.data["links"][0]["suspended"])

    def test_unsuspended_link_says_so(self):
        self.authenticate(self.owner)
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        item = res.data["links"][0]
        self.assertFalse(item["suspended"])
        self.assertIsNone(item["suspendedReason"])

    def test_a_plain_place_member_does_not_get_the_flag(self):
        self.demote_maker()
        self.authenticate(self.a)
        res = self.client.get(
            LINKS,
            {
                "team_id": str(self.team.team_id),
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("suspended", res.data["links"][0])


class ReconfirmTests(SuspendBase):
    def reconfirm(self, actor):
        self.authenticate(actor)
        return self.client.post(RECONFIRM, {"link_id": self.the_link.pk}, format="json")

    def test_place_manager_reconfirms_and_becomes_the_creator(self):
        self.demote_maker()
        self.join(self.b)  # joined while suspended: not in
        self.assertFalse(self.in_project(self.b))
        res = self.reconfirm(self.owner)
        self.assertEqual(res.status_code, 200, res.data)
        link = self.reload()
        self.assertIsNone(link.suspended_at)
        self.assertEqual(link.suspended_reason, "")
        self.assertEqual(link.created_by_id, self.owner.id)
        self.assertFalse(res.data["link"]["suspended"])
        # The link works again and catches the group up.
        self.assertTrue(self.in_project(self.b))
        self.assertTrue(
            SecurityEvent.objects.filter(
                team_id=self.team.team_id, metadata__change="link_reconfirmed"
            ).exists()
        )

    def test_someone_who_cannot_manage_the_place_cannot_reconfirm(self):
        self.demote_maker()
        for actor in (self.a, self.maker):
            res = self.reconfirm(actor)
            self.assertIn(res.status_code, (403, 404), actor.username)
        self.assertIsNotNone(self.reload().suspended_at)

    def test_reconfirm_of_a_link_that_is_not_suspended_is_a_conflict(self):
        res = self.reconfirm(self.owner)
        self.assertEqual(res.status_code, 409)

    def test_unlink_still_works_for_the_place_manager(self):
        self.demote_maker()
        self.authenticate(self.owner)
        res = self.client.delete(LINKS, {"link_id": self.the_link.pk}, format="json")
        self.assertEqual(res.status_code, 200)


class ReconcileTests(SuspendBase):
    def test_reconcile_flags_but_dry_run_does_not(self):
        # Rights were lost without a hook running (a direct row change).
        ProjectMembers.objects.filter(project=self.project, attendee=self.maker).update(
            member_role="viewer"
        )
        call_command("reconcile_group_links", stdout=StringIO())
        self.assertIsNone(self.reload().suspended_at)
        out = StringIO()
        call_command("reconcile_group_links", "--apply", stdout=out)
        self.assertEqual(self.reload().suspended_reason, "creator_lost_rights")
        self.assertIn("suspended", out.getvalue())

    def test_reconcile_does_not_add_people_through_a_suspended_link(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.maker).update(
            member_role="viewer"
        )
        MentionGroupMembers.objects.create(team=self.team, group=self.group, user=self.b)
        call_command("reconcile_group_links", "--apply", stdout=StringIO())
        self.assertFalse(self.in_project(self.b))


class SuspendSwitchOffTests(LinkBase):
    def test_switch_off_leaving_the_team_suspends_nothing(self):
        maker = mk("lkmaker2", self.team)
        link = MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
            created_by=maker,
        )
        group_links.user_left_team(self.team.team_id, maker.id)
        link.refresh_from_db()
        self.assertIsNone(link.suspended_at)
