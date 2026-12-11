"""Small additive fields on the mention group link API (MIP-2962): the lock reason code and place
name, per-link people counts, `isPrivate` on link entries, `error_code` on refusals. Every field is
behind the links switch and none may reveal a place the viewer cannot see."""

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupRole,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.tests.test_mention_group_links import GROUPS, LINKS, LinkBase

NEW_GROUP_KEYS = {"lockReasonCode", "lockPlace"}


def _group_row(res, group):
    return next(g for g in res.data["mentionGroups"] if g["groupId"] == group.group_id)


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class LockFieldsTests(LinkBase):
    def _list(self, actor):
        self.authenticate(actor)
        return self.client.get(GROUPS, {"team_id": str(self.team.team_id), "include": "lockPlace"})

    def test_list_without_include_has_the_code_but_no_place(self):
        self.assertEqual(self.link().status_code, 201)
        self.authenticate(self.owner)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        row = _group_row(res, self.group)
        self.assertEqual(row["lockReasonCode"], "locked_private_place")
        self.assertNotIn("lockPlace", row)

    def test_put_answer_carries_the_place_for_who_can_see_it(self):
        self.assertEqual(self.link().status_code, 201)
        self.authenticate(self.owner)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "description": "d"}, format="json"
        )
        self.assertEqual(res.data["lockPlace"]["name"], "Secret")
        MentionGroupRole.objects.create(group=self.group, user=self.a, role="owner")
        self.authenticate(self.a)  # an owner who is not in the private project
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "description": "e"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.data["lockPlace"])
        self.assertNotIn("Secret", res.content.decode())

    def test_unlocked_group_has_a_null_code_and_no_place(self):
        row = _group_row(self._list(self.owner), self.group)
        self.assertIsNone(row["lockReasonCode"])
        self.assertNotIn("lockPlace", row)

    def test_locked_group_gives_the_code_and_the_place_name_to_who_can_see_it(self):
        self.assertEqual(self.link().status_code, 201)
        row = _group_row(self._list(self.owner), self.group)
        self.assertTrue(row["locked"])
        self.assertEqual(row["lockReasonCode"], "locked_private_place")
        self.assertEqual(row["lockPlace"], {"targetType": "project", "name": "Secret"})
        # the English text stays as it was
        self.assertTrue(row["lockReason"])

    def test_more_locked_groups_on_the_same_place_add_no_queries(self):
        self.assertEqual(self.link().status_code, 201)

        def queries(actor):
            self.authenticate(actor)
            with CaptureQueriesContext(connection) as ctx:
                self._list(actor)
            return len(ctx.captured_queries)

        def add_locked_group(name):
            group = MentionGroupMaster.objects.create(
                team=self.team, group_name=name, created_by=self.owner
            )
            MentionGroupLink.objects.create(
                team=self.team,
                group=group,
                target_type="project",
                target_id=str(self.project.project_id),
                role="viewer",
            )

        # From two groups on: the first without a role row also costs the team role lookup.
        add_locked_group("second")
        two = {actor: queries(actor) for actor in (self.owner, self.a)}
        add_locked_group("third")
        add_locked_group("fourth")
        self.assertEqual({actor: queries(actor) for actor in (self.owner, self.a)}, two)
        places = [g["lockPlace"] for g in self._list(self.owner).data["mentionGroups"]]
        self.assertEqual(places, [{"targetType": "project", "name": "Secret"}] * 4)
        self.assertEqual(
            [g["lockPlace"] for g in self._list(self.a).data["mentionGroups"]], [None] * 4
        )

    def test_viewer_who_cannot_see_the_place_gets_no_name(self):
        self.assertEqual(self.link().status_code, 201)
        res = self._list(self.a)  # not in the private project
        row = _group_row(res, self.group)
        self.assertEqual(row["lockReasonCode"], "locked_private_place")
        self.assertIsNone(row["lockPlace"])
        self.assertNotIn("Secret", res.content.decode())

    def test_second_visible_private_place_is_named_when_the_first_is_hidden(self):
        hidden = ProjectMaster.objects.create(
            team=self.team, project_name="Hidden One", owner=self.a, is_private=True, is_hidden=True
        )
        ProjectMembers.objects.create(project=hidden, attendee=self.a, member_role="editor")
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(hidden.project_id),
            role="viewer",
        )
        self.assertEqual(self.link().status_code, 201)
        res = self._list(self.owner)
        self.assertEqual(_group_row(res, self.group)["lockPlace"]["name"], "Secret")
        self.assertNotIn("Hidden One", res.content.decode())


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class LinkEntryFieldsTests(LinkBase):
    def test_counts_and_is_private(self):
        # a is in the project by hand before the link; b and c are brought in by it
        ProjectMembers.objects.create(project=self.project, attendee=self.a, member_role="viewer")
        self.join(self.a, self.b, self.c)
        self.assertEqual(self.link().status_code, 201)
        self.authenticate(self.owner)
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        self.assertEqual(res.status_code, 200)
        (item,) = res.data["links"]
        self.assertEqual(item["placeName"], "Secret")
        self.assertIs(item["isPrivate"], True)
        self.assertEqual(item["broughtCount"], 2)
        self.assertEqual(item["alsoByHandCount"], 1)
        # old fields are all still there
        for key in ("linkId", "groupId", "groupName", "targetType", "targetId", "role"):
            self.assertIn(key, item)

    def test_public_place_is_not_private(self):
        public = ProjectMaster.objects.create(
            team=self.team, project_name="Open", owner=self.owner, is_private=False
        )
        ProjectMembers.objects.create(project=public, attendee=self.owner, member_role="editor")
        self.assertEqual(self.link(target_id=public.project_id).status_code, 201)
        self.authenticate(self.owner)
        (item,) = self.client.get(LINKS, {"group_id": self.group.group_id}).data["links"]
        self.assertIs(item["isPrivate"], False)
        self.assertEqual((item["broughtCount"], item["alsoByHandCount"]), (0, 0))

    def test_hidden_place_entry_has_no_flag_and_no_counts(self):
        # A group owner who is a plain member cannot see a hidden project they are not in.
        group = MentionGroupMaster.objects.create(
            team=self.team, group_name="other", created_by=self.a
        )
        MentionGroupRole.objects.create(group=group, user=self.a, role="owner")
        hidden = ProjectMaster.objects.create(
            team=self.team, project_name="Nope", owner=self.owner, is_private=True, is_hidden=True
        )
        link = MentionGroupLink.objects.create(
            team=self.team,
            group=group,
            target_type="project",
            target_id=str(hidden.project_id),
            role="viewer",
        )
        self.authenticate(self.a)
        res = self.client.get(LINKS, {"group_id": group.group_id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["links"], [{"linkId": link.pk, "hidden": True}])
        self.assertNotIn("Nope", res.content.decode())


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class ErrorCodeTests(LinkBase):
    def test_locked_member_change(self):
        self.assertEqual(self.link().status_code, 201)
        res = self.add_member(self.a, self.b)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error_code"], "locked")

    def test_members_policy_managers(self):
        self.group.members_policy = "managers"
        self.group.save()
        res = self.add_member(self.a, self.b)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error_code"], "members_policy_managers")

    def test_rename_and_delete_not_owner(self):
        self.group.members_policy = "managers"
        self.group.save()
        self.authenticate(self.a)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "group_name": "x"}, format="json"
        )
        self.assertEqual((res.status_code, res.data["error_code"]), (403, "not_owner"))
        res = self.client.delete(GROUPS, {"group_id": self.group.group_id}, format="json")
        self.assertEqual((res.status_code, res.data["error_code"]), (403, "not_owner"))

    def test_policy_change_codes(self):
        self.authenticate(self.a)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "managers"}, format="json"
        )
        self.assertEqual((res.status_code, res.data["error_code"]), (403, "not_owner"))
        self.link()
        self.group.members_policy = "managers"
        self.group.save()
        self.authenticate(self.owner)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "anyone"}, format="json"
        )
        self.assertEqual((res.status_code, res.data["error_code"]), (409, "locked"))


class SwitchOffFieldsTests(LinkBase):
    def test_payload_has_none_of_the_new_fields_and_refusals_are_unchanged(self):
        self.authenticate(self.owner)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        row = _group_row(res, self.group)
        self.assertFalse(NEW_GROUP_KEYS & set(row))
        self.assertNotIn("lockReason", row)
        self.assertEqual(self.client.get(LINKS, {"group_id": self.group.group_id}).status_code, 404)
        self.assertNotIn("error_code", self.client.put(GROUPS, {"group_id": 0}, format="json").data)
