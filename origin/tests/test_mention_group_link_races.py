"""Group links: the group row is locked while links and members change, bounded work per request,
and length checks on name and description (MIP-2974)."""

from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.tests.test_mention_group_links import GROUPS, MEMBERS, LinkBase, mk


def _lock_before_links(queries):
    """True when a `FOR UPDATE` read of the group table comes before the first read of the links
    table (so the lock is taken before anything is computed from the links)."""
    sqls = [q["sql"] for q in queries]
    lock = next(
        (
            i
            for i, s in enumerate(sqls)
            if "FOR UPDATE" in s and "origin_mentiongroupmaster" in s.split("FOR UPDATE")[0]
        ),
        None,
    )
    links = next(
        (
            i
            for i, s in enumerate(sqls)
            if s.startswith("SELECT") and 'FROM "origin_mentiongrouplink"' in s
        ),
        None,
    )
    return lock is not None and (links is None or lock < links)


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class GroupRowLockTests(LinkBase):
    def test_adding_members_locks_the_group_before_reading_its_links(self):
        self.link()
        with CaptureQueriesContext(connection) as ctx:
            res = self.add_member(self.owner, self.a)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(_lock_before_links(ctx.captured_queries))

    def test_removing_a_member_locks_the_group_before_reading_its_links(self):
        self.join(self.a)
        self.link()
        with CaptureQueriesContext(connection) as ctx:
            res = self.remove_member(self.owner, self.a)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(_lock_before_links(ctx.captured_queries))

    def test_creating_a_link_locks_the_group(self):
        with CaptureQueriesContext(connection) as ctx:
            res = self.link()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(
            any(
                "FOR UPDATE" in q["sql"] and "origin_mentiongroupmaster" in q["sql"]
                for q in ctx.captured_queries
            )
        )

    def test_a_member_refused_by_the_lock_added_after_the_link_stays_refused(self):
        # The state used for the check is read after the lock, so a link made just before is seen.
        self.link()
        res = self.add_member(self.a, self.b)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error_code"], "locked")


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class BoundedAddsTests(LinkBase):
    def post_many(self, users):
        self.authenticate(self.owner)
        return self.client.post(
            MEMBERS,
            {"group_id": self.group.group_id, "user_ids": [str(u.id) for u in users]},
            format="json",
        )

    def test_a_linked_group_takes_a_limited_number_of_new_people_per_request(self):
        self.link()
        users = [self.a, self.b, self.c]
        with mock.patch("origin.services.group_links.MAX_LINKED_ADDS_PER_REQUEST", 2):
            res = self.post_many(users)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["limit"], 2)
        self.assertIn("2", res.data["error"])
        self.assertEqual(MentionGroupMembers.objects.filter(group=self.group).count(), 0)

    def test_the_limit_counts_new_people_only(self):
        self.link()
        self.join(self.a, self.b)
        with mock.patch("origin.services.group_links.MAX_LINKED_ADDS_PER_REQUEST", 2):
            res = self.post_many([self.a, self.b, self.c])
        self.assertEqual(res.status_code, 201, res.data)

    def test_an_unlinked_group_is_not_limited(self):
        with mock.patch("origin.services.group_links.MAX_LINKED_ADDS_PER_REQUEST", 1):
            res = self.post_many([self.a, self.b, self.c])
        self.assertEqual(res.status_code, 201, res.data)


class NameLengthTests(LinkBase):
    def create(self, **body):
        self.authenticate(self.owner)
        return self.client.post(GROUPS, {"team_id": str(self.team.team_id), **body}, format="json")

    def test_create_refuses_a_name_over_40_characters(self):
        res = self.create(group_name="x" * 41)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(MentionGroupMaster.objects.filter(group_name="x" * 41).exists())

    def test_create_refuses_a_description_over_120_characters(self):
        res = self.create(group_name="okname", description="d" * 121)
        self.assertEqual(res.status_code, 400)

    def test_create_accepts_the_longest_values(self):
        res = self.create(group_name="x" * 40, description="d" * 120)
        self.assertEqual(res.status_code, 201, res.data)

    def test_put_refuses_long_values(self):
        self.authenticate(self.owner)
        for body in ({"group_name": "x" * 41}, {"description": "d" * 121}):
            res = self.client.put(GROUPS, {"group_id": self.group.group_id, **body}, format="json")
            self.assertEqual(res.status_code, 400, body)
        self.group.refresh_from_db()
        self.assertEqual(self.group.group_name, "design")

    def test_put_accepts_the_longest_values(self):
        self.authenticate(self.owner)
        res = self.client.put(
            GROUPS,
            {"group_id": self.group.group_id, "group_name": "y" * 40, "description": "d" * 120},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
