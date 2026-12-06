"""Mention group roles and the members lock (MIP-2939, PR 1).

With the switch off every view answers as before. With it on: the creator owns the group, a locked
group (linked to a private place) refuses a plain member's edit, team admins act as owner.
"""

from django.contrib.auth import get_user_model
from django.test import override_settings

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.services import mention_group_access as access
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

GROUPS = "/api/v2/mention-group/"
MEMBERS = "/api/v2/mention-group/members/"
ROLES = "/api/v2/mention-group/roles/"


def _mk_user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw")


class RolesBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # self.user = team owner (admin); user2 = plain viewer member
        self.owner = _mk_user("glowner")
        self.manager = _mk_user("glmanager")
        self.plain = _mk_user("glplain")
        for u in (self.owner, self.manager, self.plain):
            TeamMembers.objects.create(team=self.team, attendee=u, member_role="viewer")
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=self.group, user=self.owner, role="owner")
        MentionGroupRole.objects.create(group=self.group, user=self.manager, role="manager")

    def lock(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Secret", owner=self.owner, is_private=True
        )
        return MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(project.project_id),
            role="viewer",
        )

    def add(self, as_user, target):
        self.authenticate(as_user)
        return self.client.post(
            MEMBERS, {"group_id": self.group.group_id, "user_ids": [str(target.id)]}, format="json"
        )


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class RolesAndLockTests(RolesBase):
    def test_creator_becomes_owner_on_create(self):
        self.authenticate(self.plain)
        res = self.client.post(
            GROUPS,
            {"team_id": str(self.team.team_id), "group_name": "eng"},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["myRole"], "owner")
        self.assertTrue(
            MentionGroupRole.objects.filter(
                group_id=res.data["groupId"], user=self.plain, role="owner"
            ).exists()
        )

    def test_unlinked_group_anyone_can_add_as_before(self):
        res = self.add(self.plain, self.plain)
        self.assertEqual(res.status_code, 201)

    def test_locked_group_refuses_plain_member_add_and_remove(self):
        self.lock()
        MentionGroupMembers.objects.create(team=self.team, group=self.group, user=self.user2)
        res = self.add(self.plain, self.plain)
        self.assertEqual(res.status_code, 403)
        self.assertFalse(MentionGroupMembers.objects.filter(user=self.plain).exists())
        self.authenticate(self.plain)
        res = self.client.delete(
            MEMBERS, {"group_id": self.group.group_id, "user_id": str(self.user2.id)}, format="json"
        )
        self.assertEqual(res.status_code, 403)
        self.assertTrue(MentionGroupMembers.objects.filter(user=self.user2).exists())

    def test_locked_group_allows_owner_manager_and_team_admin(self):
        self.lock()
        for actor, target in (
            (self.owner, self.plain),
            (self.manager, self.user2),
            (self.user, self.owner),
        ):
            self.assertEqual(self.add(actor, target).status_code, 201, actor.username)

    def test_locked_group_member_may_leave_themselves(self):
        self.lock()
        MentionGroupMembers.objects.create(team=self.team, group=self.group, user=self.plain)
        self.authenticate(self.plain)
        res = self.client.delete(
            MEMBERS, {"group_id": self.group.group_id, "user_id": str(self.plain.id)}, format="json"
        )
        self.assertEqual(res.status_code, 200)

    def test_public_place_link_does_not_lock(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Open", owner=self.owner, is_private=False
        )
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(project.project_id),
            role="viewer",
        )
        self.assertEqual(self.add(self.plain, self.plain).status_code, 201)
        # linked: rename is for owners now
        self.authenticate(self.plain)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "group_name": "x"}, format="json"
        )
        self.assertEqual(res.status_code, 403)

    def test_policy_managers_refuses_plain_member_without_link(self):
        self.group.members_policy = "managers"
        self.group.save()
        self.assertEqual(self.add(self.plain, self.plain).status_code, 403)
        self.assertEqual(self.add(self.manager, self.plain).status_code, 201)

    def test_rename_and_delete_rules(self):
        self.lock()
        self.authenticate(self.manager)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "description": "d"}, format="json"
        )
        self.assertEqual(res.status_code, 403)
        res = self.client.delete(GROUPS, {"group_id": self.group.group_id}, format="json")
        self.assertEqual(res.status_code, 403)
        self.authenticate(self.owner)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "description": "d"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.authenticate(self.user)  # team admin acts as owner
        res = self.client.delete(GROUPS, {"group_id": self.group.group_id}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_policy_change_rules(self):
        self.authenticate(self.manager)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "managers"}, format="json"
        )
        self.assertEqual(res.status_code, 403)
        self.authenticate(self.owner)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "managers"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["membersPolicy"], "managers")
        self.lock()
        # locked: the effective policy is managers and the stored one cannot be lowered
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "anyone"}, format="json"
        )
        self.assertEqual(res.status_code, 409)
        self.group.refresh_from_db()
        self.assertEqual(self.group.members_policy, "managers")
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "bogus"}, format="json"
        )
        self.assertEqual(res.status_code, 400)

    def test_locked_group_payload_and_list(self):
        self.lock()
        self.authenticate(self.manager)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        g = res.data["mentionGroups"][0]
        self.assertTrue(g["locked"])
        self.assertEqual(g["effectivePolicy"], "managers")
        self.assertEqual(g["myRole"], "manager")
        self.assertEqual(g["linkCount"], 1)
        self.assertEqual(len(g["roles"]), 2)

    def test_folder_visibility_decides_the_lock(self):
        from origin.models.note.personal_note_models import PersonalNoteFolder

        public = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.owner, name="Pub", scope="team", visibility="public"
        )
        child = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.owner,
            name="Child",
            scope="team",
            parent_folder_id=public.folder_id,
        )
        private = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.owner, name="Priv", scope="team", visibility="private"
        )

        def link(folder):
            return MentionGroupLink(
                team=self.team,
                group=self.group,
                target_type="team_folder",
                target_id=str(folder.folder_id),
                role="3",
            )

        self.assertEqual(access.private_target_keys([link(public), link(child)]), set())
        self.assertEqual(
            access.private_target_keys([link(private)]), {("team_folder", str(private.folder_id))}
        )

    def test_personal_note_and_missing_place_are_private(self):
        link = MentionGroupLink(
            team=self.team, group=self.group, target_type="personal_note", target_id="5", role="3"
        )
        gone = MentionGroupLink(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id="999999",
            role="viewer",
        )
        self.assertEqual(
            access.private_target_keys([link, gone]),
            {("personal_note", "5"), ("project", "999999")},
        )


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class RolesEndpointTests(RolesBase):
    def post(self, as_user, user, role):
        self.authenticate(as_user)
        return self.client.post(
            ROLES,
            {"group_id": self.group.group_id, "user_id": str(user.id), "role": role},
            format="json",
        )

    def test_owner_sets_and_clears_manager(self):
        res = self.post(self.owner, self.plain, "manager")
        self.assertEqual(res.status_code, 200)
        self.assertIn({"userId": str(self.plain.id), "role": "manager"}, res.data["roles"])
        res = self.post(self.owner, self.plain, None)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(MentionGroupRole.objects.filter(user=self.plain).exists())

    def test_manager_and_plain_cannot_change_roles(self):
        self.assertEqual(self.post(self.manager, self.plain, "owner").status_code, 403)
        self.assertEqual(self.post(self.plain, self.plain, "owner").status_code, 403)

    def test_team_admin_acts_as_owner(self):
        self.assertEqual(self.post(self.user, self.plain, "owner").status_code, 200)

    def test_guest_and_outsider_cannot_hold_a_role(self):
        guest = _mk_user("glguest")
        TeamMembers.objects.create(team=self.team, attendee=guest, member_role="guest")
        outsider = _mk_user("gloutsider")
        self.assertEqual(self.post(self.owner, guest, "manager").status_code, 400)
        self.assertEqual(self.post(self.owner, outsider, "manager").status_code, 400)

    def test_bad_role_refused(self):
        self.assertEqual(self.post(self.owner, self.plain, "admin").status_code, 400)


class SwitchOffTests(RolesBase):
    """Switch off (the default): nothing changes, new endpoints answer 404."""

    def test_locked_group_is_not_enforced(self):
        self.lock()
        self.assertEqual(self.add(self.plain, self.plain).status_code, 201)

    def test_plain_member_can_rename_and_delete_as_before(self):
        self.authenticate(self.plain)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "group_name": "new"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("myRole", res.data)
        res = self.client.delete(GROUPS, {"group_id": self.group.group_id}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_payload_has_no_new_fields_and_create_makes_no_owner(self):
        self.authenticate(self.plain)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        self.assertNotIn("locked", res.data["mentionGroups"][0])
        res = self.client.post(
            GROUPS, {"team_id": str(self.team.team_id), "group_name": "eng"}, format="json"
        )
        self.assertFalse(MentionGroupRole.objects.filter(group_id=res.data["groupId"]).exists())

    def test_roles_endpoint_and_policy_404(self):
        self.authenticate(self.owner)
        res = self.client.post(
            ROLES,
            {"group_id": self.group.group_id, "user_id": str(self.plain.id), "role": "owner"},
            format="json",
        )
        self.assertEqual(res.status_code, 404)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "managers"}, format="json"
        )
        self.assertEqual(res.status_code, 404)

    @override_settings(MENTION_GROUP_LINKS_TEAMS=frozenset())
    def test_team_list_turns_it_on_for_that_team_only(self):
        with override_settings(MENTION_GROUP_LINKS_TEAMS=frozenset({str(self.team.team_id)})):
            self.lock()
            self.assertEqual(self.add(self.plain, self.plain).status_code, 403)


class MigrationTests(BaseAPITestCase):
    def test_creator_owner_backfill(self):
        import importlib

        from django.apps import apps

        mod = importlib.import_module("origin.migrations.0319_mention_group_links_mip2939")
        guest = _mk_user("mgguest")
        TeamMembers.objects.create(team=self.team, attendee=guest, member_role="guest")
        gone = _mk_user("mggone")
        TeamMembers.objects.create(team=self.team, attendee=gone, is_deleted=True)
        live = MentionGroupMaster.objects.create(
            team=self.team, group_name="a", created_by=self.user2
        )
        by_guest = MentionGroupMaster.objects.create(
            team=self.team, group_name="b", created_by=guest
        )
        by_gone = MentionGroupMaster.objects.create(team=self.team, group_name="c", created_by=gone)
        deleted = MentionGroupMaster.objects.create(
            team=self.team, group_name="d", created_by=self.user2, is_deleted=True
        )
        mod.creators_become_owners(apps, None)
        mod.creators_become_owners(apps, None)  # idempotent
        owned = set(MentionGroupRole.objects.values_list("group_id", flat=True))
        self.assertEqual(owned, {live.group_id})
        self.assertNotIn(by_guest.group_id, owned)
        self.assertNotIn(by_gone.group_id, owned)
        self.assertNotIn(deleted.group_id, owned)
