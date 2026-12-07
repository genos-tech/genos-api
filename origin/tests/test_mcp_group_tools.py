"""MCP and agent tools that take a mention group (MIP-2941): `manage_project_members` and
`manage_note_sharing` ('add_group' / 'share_group' / 'unlink_group'), `list_mention_groups`,
`manage_group_access`, and `via_groups` on the rosters.

The rules are the REST endpoints' own (`services/group_link_actions.py`); what is pinned here is
what a tool answers: the switch off ("not available for this team yet", existing behaviour
unchanged), the permission rules of the spec, the once/sync choice, and the not-found answers.
"""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupLinkHold,
    MentionGroupMaster,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools import MCP_ONLY_REGISTRY, REGISTRY, ToolContext
from origin.search_engine.agent.tools.base import ToolError
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_OWNER

User = get_user_model()
ON = override_settings(MENTION_GROUP_LINKS_ENABLED=True)
NOT_YET = "not available for this team yet"


def mk(name, team=None, role="viewer"):
    u = User.objects.create_user(username=name, email=f"{name}@example.com", password="pw")
    if team is not None:
        TeamMembers.objects.create(team=team, attendee=u, member_role=role)
    return u


class GroupToolBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.owner = mk("gtowner", self.team, "editor")
        self.a = mk("gta", self.team)
        self.b = mk("gtb", self.team)
        self.outsider = mk("gtout")  # not on the team
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=self.group, user=self.owner, role="owner")
        for u in (self.a, self.b):
            MentionGroupMembers.objects.create(team=self.team, group=self.group, user=u)
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Atlas", owner=self.owner, is_private=True
        )
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=self.owner, member_role="editor"
        )

    def ctx(self, user=None):
        return ToolContext(team_id=str(self.team.team_id), user_id=str((user or self.owner).id))

    def run_tool(self, name, args, user=None):
        return (REGISTRY.get(name) or MCP_ONLY_REGISTRY[name]).run(args, self.ctx(user))

    def refused(self, name, args, message, user=None):
        with self.assertRaises(ToolError) as caught:
            self.run_tool(name, args, user)
        self.assertIn(message, str(caught.exception))
        return str(caught.exception)

    def project_args(self, **extra):
        return {
            "action": "add_group",
            "project_id": self.project.project_id,
            "group_id": self.group.group_id,
            **extra,
        }

    def project_rows(self):
        return ProjectMembers.objects.filter(project=self.project)


class SwitchOffTests(GroupToolBase):
    """With the switch off every group parameter says so, and nothing changes."""

    def test_project_group_actions_are_not_available(self):
        for action in ("add_group", "unlink_group"):
            self.refused(
                "manage_project_members",
                self.project_args(action=action, mode="sync"),
                NOT_YET,
            )
        self.assertEqual(self.project_rows().count(), 1)
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_note_group_actions_are_not_available(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.owner, title="N", body=[]
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.owner, note_id=note.note_id, note_type=1, role_id=ROLE_OWNER
        )
        self.refused(
            "manage_note_sharing",
            {
                "action": "share_group",
                "note_type": "personal",
                "note_id": note.note_id,
                "group_id": self.group.group_id,
                "mode": "once",
            },
            NOT_YET,
        )
        self.assertEqual(NotePermissionMaster.objects.filter(note_id=note.note_id).count(), 1)

    def test_role_and_policy_are_not_available(self):
        self.refused(
            "manage_group_access",
            {"action": "set_policy", "group_id": self.group.group_id, "policy": "managers"},
            NOT_YET,
        )
        self.group.refresh_from_db()
        self.assertEqual(self.group.members_policy, "anyone")

    def test_listing_groups_has_no_new_fields_and_rosters_no_via(self):
        out = self.run_tool("list_mention_groups", {})
        self.assertFalse(out["links_available"])
        self.assertEqual(set(out["groups"][0]), {"group_id", "name", "description", "member_count"})
        self.assertEqual(out["groups"][0]["member_count"], 2)
        roster = self.run_tool("list_project_members", {"project_id": self.project.project_id})
        self.assertTrue(all("via_groups" not in m for m in roster["members"]))

    def test_plain_add_is_unchanged(self):
        out = self.run_tool(
            "manage_project_members",
            {
                "action": "add",
                "project_id": self.project.project_id,
                "user_id": str(self.a.id),
            },
        )
        self.assertFalse(out["already_member"])
        self.assertTrue(self.project_rows().filter(attendee=self.a).exists())


@ON
class ProjectGroupTests(GroupToolBase):
    def test_mode_is_not_guessed(self):
        message = self.refused("manage_project_members", self.project_args(), "Choose `mode`")
        self.assertIn("2 people", message)
        self.assertIn("Nothing was changed", message)
        self.assertEqual(self.project_rows().count(), 1)

    def test_once_adds_the_people_and_keeps_no_link(self):
        out = self.run_tool("manage_project_members", self.project_args(mode="once"))
        self.assertEqual((out["added"], out["already_members"]), (2, 0))
        self.assertEqual(self.project_rows().count(), 3)
        self.assertFalse(MentionGroupLink.objects.exists())
        # Later joiners get nothing: it was one time.
        MentionGroupMembers.objects.create(
            team=self.team, group=self.group, user=mk("gtc", self.team)
        )
        self.assertEqual(self.project_rows().count(), 3)

    def test_once_twice_adds_nobody_new(self):
        self.run_tool("manage_project_members", self.project_args(mode="once"))
        out = self.run_tool("manage_project_members", self.project_args(mode="once"))
        self.assertEqual((out["added"], out["already_members"]), (0, 2))

    def test_sync_links_adds_and_records_holds(self):
        out = self.run_tool("manage_project_members", self.project_args(mode="sync"))
        self.assertEqual((out["added"], out["role"]), (2, "viewer"))
        link = MentionGroupLink.objects.get()
        self.assertEqual(
            (link.target_type, link.target_id), ("project", str(self.project.project_id))
        )
        self.assertEqual(MentionGroupLinkHold.objects.filter(link=link).count(), 2)
        self.assertEqual(
            set(self.project_rows().values_list("member_role", flat=True)), {"editor", "viewer"}
        )

    def test_sync_with_an_editor_role(self):
        self.run_tool("manage_project_members", self.project_args(mode="sync", role="editor"))
        self.assertEqual(MentionGroupLink.objects.get().role, "editor")

    def test_sync_needs_manage_rights_and_suggests_once(self):
        # A plain member of the project may add people, but not link a group.
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=self.a, member_role="viewer"
        )
        message = self.refused(
            "manage_project_members",
            self.project_args(mode="sync"),
            "Only the place's managers",
            user=self.a,
        )
        self.assertIn("mode` 'once'", message)
        self.assertFalse(MentionGroupLink.objects.exists())
        out = self.run_tool("manage_project_members", self.project_args(mode="once"), user=self.a)
        self.assertEqual(out["added"], 1)  # b; a is in already

    def test_a_project_the_caller_is_not_in_reads_as_missing(self):
        self.refused(
            "manage_project_members",
            self.project_args(mode="sync"),
            "not a member of this project",
            user=self.b,
        )

    def test_unknown_and_other_team_groups_read_the_same(self):
        other = TeamMaster.objects.create(
            team_name="Else", team_email="e@example.com", owner=self.outsider
        )
        TeamMembers.objects.create(team=other, attendee=self.outsider)
        foreign = MentionGroupMaster.objects.create(
            team=other, group_name="design", created_by=self.outsider
        )
        for group_id in (999999, foreign.group_id):
            self.refused(
                "manage_project_members",
                self.project_args(mode="sync", group_id=group_id),
                f"Mention group {group_id} not found",
            )

    def test_unlink_keeps_people_by_default_and_can_remove_them(self):
        self.run_tool("manage_project_members", self.project_args(mode="sync"))
        out = self.run_tool(
            "manage_project_members", {**self.project_args(), "action": "unlink_group"}
        )
        self.assertEqual(out["removed"], 0)
        self.assertEqual(self.project_rows().count(), 3)
        self.assertFalse(MentionGroupLink.objects.exists())

        self.run_tool("manage_project_members", self.project_args(mode="sync"))
        out = self.run_tool(
            "manage_project_members",
            {**self.project_args(), "action": "unlink_group", "keep_people": False},
        )
        self.assertEqual(out["removed"], 0)  # both were already members by hand: they stay

    def test_unlink_removes_people_only_there_through_the_group(self):
        ProjectMembers.objects.filter(attendee=self.a).delete()
        ProjectMembers.objects.filter(attendee=self.b).delete()
        self.run_tool("manage_project_members", self.project_args(mode="sync"))
        out = self.run_tool(
            "manage_project_members",
            {**self.project_args(), "action": "unlink_group", "keep_people": False},
        )
        self.assertEqual(out["removed"], 2)
        self.assertEqual(self.project_rows().count(), 1)

    def test_unlink_without_a_link_is_not_found(self):
        self.refused(
            "manage_project_members",
            {**self.project_args(), "action": "unlink_group"},
            "not linked",
        )

    def test_roster_shows_via_groups(self):
        self.run_tool("manage_project_members", self.project_args(mode="sync"))
        roster = self.run_tool("list_project_members", {"project_id": self.project.project_id})
        by_name = {m["username"]: m for m in roster["members"]}
        self.assertEqual(by_name["gta"]["via_groups"], ["@design"])
        self.assertNotIn("via_groups", by_name["gtowner"])

    def test_the_same_result_as_the_rest_endpoint(self):
        """The tool and the endpoint call one function: linking by either gives the same rows."""
        self.authenticate(self.owner)
        response = self.client.post(
            "/api/v2/mention-group/links/",
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["added"], 2)
        self.refused("manage_project_members", self.project_args(mode="sync"), "already linked")


@ON
class NoteGroupTests(GroupToolBase):
    def setUp(self):
        super().setUp()
        self.note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.owner, title="Plan", body=[]
        )
        NotePermissionMaster.objects.create(
            team=self.team,
            user=self.owner,
            note_id=self.note.note_id,
            note_type=1,
            role_id=ROLE_OWNER,
        )

    def args(self, **extra):
        return {
            "action": "share_group",
            "note_type": "personal",
            "note_id": self.note.note_id,
            "group_id": self.group.group_id,
            **extra,
        }

    def rows(self):
        return NotePermissionMaster.objects.filter(note_type=1, note_id=self.note.note_id)

    def test_mode_is_not_guessed(self):
        self.refused("manage_note_sharing", self.args(), "Choose `mode`")
        self.assertEqual(self.rows().count(), 1)

    def test_once_shares_with_each_person_and_keeps_no_link(self):
        out = self.run_tool("manage_note_sharing", self.args(mode="once", role="editor"))
        self.assertEqual(out["shared"], 2)
        self.assertEqual(self.rows().filter(role_id=2).count(), 2)
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_sync_links_and_defaults_to_viewer(self):
        out = self.run_tool("manage_note_sharing", self.args(mode="sync"))
        self.assertEqual(out["added"], 2)
        self.assertEqual(MentionGroupLink.objects.get().role, "3")
        self.assertEqual(self.rows().filter(role_id=3).count(), 2)

    def test_only_the_owner_may(self):
        NotePermissionMaster.objects.create(
            team=self.team, user=self.a, note_id=self.note.note_id, note_type=1, role_id=2
        )
        self.refused(
            "manage_note_sharing", self.args(mode="sync"), "Only the place's managers", user=self.a
        )

    def test_a_task_note_is_pointed_to_one_at_a_time(self):
        from origin.search_engine.agent.tools.note_access import NoteRef

        ref = NoteRef(family="task", code=2, note_id=7, note=self.note)
        with mock.patch(
            "origin.search_engine.agent.tools.manage_note_sharing.load_readable_note",
            return_value=ref,
        ):
            self.refused(
                "manage_note_sharing",
                {**self.args(mode="once"), "note_type": "task"},
                "My Notes and shared notes only",
            )
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_unlink_with_removal(self):
        self.run_tool("manage_note_sharing", self.args(mode="sync"))
        out = self.run_tool(
            "manage_note_sharing", {**self.args(), "action": "unlink_group", "keep_people": False}
        )
        self.assertEqual(out["removed"], 2)
        self.assertEqual(self.rows().count(), 1)

    def test_person_actions_are_unchanged(self):
        out = self.run_tool(
            "manage_note_sharing",
            {
                "action": "share",
                "note_type": "personal",
                "note_id": self.note.note_id,
                "user_id": str(self.a.id),
                "role": "viewer",
            },
        )
        self.assertEqual(out["role"], "viewer")


@ON
class GroupRoleAndListTests(GroupToolBase):
    def test_owner_sets_and_clears_a_manager(self):
        out = self.run_tool(
            "manage_group_access",
            {
                "action": "set_role",
                "group_id": self.group.group_id,
                "user_id": str(self.a.id),
                "role": "manager",
            },
        )
        self.assertEqual(out["role"], "manager")
        self.assertTrue(
            MentionGroupRole.objects.filter(group=self.group, user=self.a, role="manager").exists()
        )
        self.run_tool(
            "manage_group_access",
            {
                "action": "set_role",
                "group_id": self.group.group_id,
                "user_id": str(self.a.id),
                "role": "none",
            },
        )
        self.assertFalse(MentionGroupRole.objects.filter(group=self.group, user=self.a).exists())

    def test_a_manager_cannot_change_roles(self):
        MentionGroupRole.objects.create(group=self.group, user=self.a, role="manager")
        self.refused(
            "manage_group_access",
            {
                "action": "set_role",
                "group_id": self.group.group_id,
                "user_id": str(self.b.id),
                "role": "manager",
            },
            "Only the group's owners can change roles",
            user=self.a,
        )

    def test_role_for_someone_off_the_team_is_refused(self):
        self.refused(
            "manage_group_access",
            {
                "action": "set_role",
                "group_id": self.group.group_id,
                "user_id": str(self.outsider.id),
                "role": "manager",
            },
            "must be a member of this team",
        )

    def test_the_last_owner_stays_when_no_admin_could_act(self):
        TeamMembers.objects.filter(team=self.team).update(member_role="viewer")
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=None)
        self.refused(
            "manage_group_access",
            {
                "action": "set_role",
                "group_id": self.group.group_id,
                "user_id": str(self.owner.id),
                "role": "none",
            },
            "at least one owner",
            user=self.owner,
        )

    def test_policy_locks_when_linked_to_a_private_place_and_cannot_be_loosened(self):
        self.run_tool(
            "manage_project_members",
            {
                "action": "add_group",
                "project_id": self.project.project_id,
                "group_id": self.group.group_id,
                "mode": "sync",
            },
        )
        out = self.run_tool(
            "manage_group_access",
            {"action": "set_policy", "group_id": self.group.group_id, "policy": "anyone"},
        )
        # Stored 'anyone' already: nothing loosens, the effective policy stays locked.
        self.assertEqual(out["effective_policy"], "managers")
        self.run_tool(
            "manage_group_access",
            {"action": "set_policy", "group_id": self.group.group_id, "policy": "managers"},
        )
        message = self.refused(
            "manage_group_access",
            {"action": "set_policy", "group_id": self.group.group_id, "policy": "anyone"},
            "Linked to a private place",
        )
        self.assertIn("Nothing was changed", message)
        self.group.refresh_from_db()
        self.assertEqual(self.group.members_policy, "managers")

    def test_a_non_owner_cannot_change_the_policy(self):
        self.refused(
            "manage_group_access",
            {"action": "set_policy", "group_id": self.group.group_id, "policy": "managers"},
            "Only the group's owners",
            user=self.a,
        )

    def test_list_shows_role_policy_and_counts_but_names_places_to_owners_only(self):
        self.run_tool(
            "manage_project_members",
            {
                "action": "add_group",
                "project_id": self.project.project_id,
                "group_id": self.group.group_id,
                "mode": "sync",
            },
        )
        owner_view = self.run_tool("list_mention_groups", {})["groups"][0]
        self.assertEqual(owner_view["your_role"], "owner")
        self.assertEqual(owner_view["link_count"], 1)
        self.assertEqual(owner_view["linked_places"][0]["name"], "Atlas")
        self.assertTrue(owner_view["locked"])
        # The role holders come back with their usernames (not empty strings).
        owner_roles = {r["user_id"]: r for r in owner_view["roles"]}
        self.assertTrue(owner_roles)
        for row in owner_roles.values():
            self.assertTrue(row["username"], row)
        # A plain member sees neither the count, the private place's name nor the role holders.
        plain = self.run_tool("list_mention_groups", {}, user=self.b)["groups"][0]
        self.assertNotIn("link_count", plain)
        self.assertNotIn("linked_places", plain)
        self.assertNotIn("roles", plain)
        self.assertNotIn("Atlas", str(plain))

    def test_an_owner_who_cannot_see_the_place_gets_a_count_not_a_name(self):
        self.run_tool(
            "manage_project_members",
            {
                "action": "add_group",
                "project_id": self.project.project_id,
                "group_id": self.group.group_id,
                "mode": "sync",
            },
        )
        ProjectMembers.objects.filter(attendee=self.owner).delete()
        ProjectMaster.objects.filter(pk=self.project.pk).update(owner=self.a)
        view = self.run_tool("list_mention_groups", {})["groups"][0]
        self.assertEqual(view["linked_places"], [])
        self.assertEqual(view["hidden_places"], 1)
        self.assertNotIn("Atlas", str(view))

    def test_query_and_unknown_group(self):
        self.assertEqual(len(self.run_tool("list_mention_groups", {"query": "@des"})["groups"]), 1)
        self.assertEqual(self.run_tool("list_mention_groups", {"query": "zzz"})["groups"], [])
        self.refused("list_mention_groups", {"group_id": 999999}, "not found")


@ON
class ChannelRosterTests(GroupToolBase):
    def test_channel_roster_shows_via_groups(self):
        channel = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            title="Crew",
            is_private=True,
            owner=self.owner,
        )
        ChannelMember.objects.create(channel=channel, user=self.owner, role="owner")
        link = MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="channel",
            target_id=str(channel.id),
            role="member",
            created_by=self.owner,
        )
        ChannelMember.objects.create(channel=channel, user=self.a, role="member")
        MentionGroupLinkHold.objects.create(
            link=link, user=self.a, target_type="channel", target_id=str(channel.id)
        )
        out = self.run_tool("list_channel_members", {"channel_id": str(channel.id)})
        by_name = {m["username"]: m for m in out["members"]}
        self.assertEqual(by_name["gta"]["via_groups"], ["@design"])
        self.assertNotIn("via_groups", by_name["gtowner"])


class DeclarationTests(GroupToolBase):
    """The group arguments are declared on MCP only: the in-app agent's prompt is at its budget."""

    def test_mcp_declares_the_group_actions_and_the_app_does_not(self):
        from origin.views.public.mcp import tools as mcp_tools

        for name, actions in (
            ("manage_project_members", {"add_group", "unlink_group"}),
            ("manage_note_sharing", {"share_group", "unlink_group"}),
        ):
            published = mcp_tools.input_schema(mcp_tools.BY_NAME[name])
            self.assertTrue(actions <= set(published["properties"]["action"]["enum"]), name)
            self.assertIn("group_id", published["properties"], name)
            self.assertIn("mode", published["properties"], name)
            self.assertNotIn("user_id", published["required"], name)
            declared = REGISTRY[name].parameters_schema["properties"]
            self.assertTrue(actions.isdisjoint(declared["action"]["enum"]), name)
            self.assertNotIn("group_id", declared, name)

    def test_the_two_new_tools_are_mcp_only(self):
        for name in ("list_mention_groups", "manage_group_access"):
            self.assertIn(name, MCP_ONLY_REGISTRY)
            self.assertNotIn(name, REGISTRY)
