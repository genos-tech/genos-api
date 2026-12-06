"""MIP-2918: `todo/groups/` can hold back older completed to-dos and keep every open one."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.todo_models import ToDoCategory, ToDoGroup, ToDoItem

from .test_base import BaseAPITestCase

GROUPS = "/api/v2/todo/groups/"


class DoneWindowTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.today = timezone.localdate()

    def day(self, days_ago):
        return self.today - timedelta(days=days_ago)

    def group(self, days_ago, user=None):
        return ToDoGroup.objects.create(
            team=self.team, user=user or self.user, local_date=self.day(days_ago)
        )

    def item(self, group, done_days_ago=None, **fields):
        done = done_days_ago is not None
        return ToDoItem.objects.create(
            group=group,
            title="t",
            is_completed=done,
            ts_completed_at=(timezone.now() - timedelta(days=done_days_ago) if done else None),
            **fields,
        )

    def get(self, expect=200, **params):
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id), **params})
        self.assertEqual(res.status_code, expect, res.content)
        return res.data

    def ids(self, data):
        return [g["groupId"] for g in data["groups"]]

    def test_every_open_item_is_sent_however_old_or_far_ahead(self):
        ancient, ahead = self.group(900), self.group(-5)
        self.item(ancient)
        self.item(ahead)
        self.assertEqual(self.ids(self.get(done_days=7)), [ahead.group_id, ancient.group_id])

    def test_seven_days_counting_today_are_whole(self):
        inside, outside = self.group(6), self.group(7)
        self.item(inside, 6)
        self.item(outside, 7)
        data = self.get(done_days=7)
        self.assertEqual(self.ids(data), [inside.group_id])
        self.assertEqual(data["doneSince"], self.day(6).isoformat())
        self.assertEqual(data["older"], {"items": 1, "groups": 1})

    def test_an_older_open_day_holds_back_its_completed_items(self):
        tag = ToDoCategory.objects.create(team=self.team, user=self.user, name="a")
        group = self.group(40)
        open_item = self.item(group)
        self.item(group, 40, category=tag)
        self.item(group, 40)
        data = self.get(done_days=7)
        (sent,) = data["groups"]
        self.assertEqual([i["itemId"] for i in sent["items"]], [open_item.item_id])
        self.assertEqual(
            sent["heldBack"], {"items": 2, "byCategory": {str(tag.category_id): 1, "none": 1}}
        )
        self.assertEqual(data["older"], {"items": 2, "groups": 1})

    def test_a_to_do_and_its_sub_items_stay_together(self):
        group = self.group(40)
        parent = self.item(group, 40)
        child = self.item(group, parent_item=parent)
        (sent,) = self.get(done_days=7)["groups"]
        self.assertEqual({i["itemId"] for i in sent["items"]}, {parent.item_id, child.item_id})
        self.assertEqual(sent["heldBack"]["items"], 0)

    def test_an_old_item_completed_today_stays(self):
        group = self.group(60)
        self.item(group, 0)
        data = self.get(done_days=7)
        self.assertEqual(self.ids(data), [group.group_id])
        self.assertEqual(data["older"]["items"], 0)

    def test_whole_days_are_sent_whole(self):
        group = self.group(60)
        self.item(group, 60)
        data = self.get(done_days=7, whole_days=self.day(60).isoformat())
        self.assertEqual(len(data["groups"][0]["items"]), 1)
        self.assertEqual(data["older"], {"items": 0, "groups": 0})

    def test_the_next_page_skips_a_gap_and_ends(self):
        self.item(self.group(1), 1)
        self.item(self.group(200), 200)
        self.item(self.group(900), 900)
        self.item(self.group(100, user=self.user2), 100)  # another person's: never counted
        first = self.get(done_days=7)
        self.assertEqual(first["nextDoneSince"], self.day(229).isoformat())
        self.assertEqual(first["older"]["items"], 2)
        second = self.get(done_since=first["nextDoneSince"])
        self.assertEqual(second["nextDoneSince"], self.day(929).isoformat())
        last = self.get(done_since=second["nextDoneSince"])
        self.assertIsNone(last["nextDoneSince"])
        self.assertEqual(len(last["groups"]), 3)

    def test_unusable_values_are_refused(self):
        since = self.day(1).isoformat()
        for params in (
            {"done_days": "0"},
            {"done_days": "366"},
            {"done_since": "x"},
            {"done_since": since, "whole_days": "x"},
            {"done_since": since, "whole_days": ",".join([since] * 32)},
            {"done_days": "7", "recent_days": "30"},
            {"done_days": "7", "from": since},
        ):
            self.get(expect=400, **params)

    def test_queries_do_not_grow_with_groups(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.get(done_days=7)
            return len(ctx.captured_queries)

        def seed(n):
            self.item(self.group(n))
            old = self.group(40 + n)
            self.item(old)
            self.item(old, 40)
            self.item(self.group(90 + n), 90)

        seed(1)
        few = count()
        for n in range(2, 10):
            seed(n)
        self.assertEqual(count(), few)

    def test_one_item_with_its_day_for_its_owner_only(self):
        item = self.item(self.group(60), 60)
        url = f"/api/v2/todo/items/{item.item_id}/"
        res = self.client.get(url)
        self.assertEqual(res.data["localDate"], self.day(60).isoformat())
        self.authenticate(self.user2)
        self.assertEqual(self.client.get(url).status_code, 403)
