"""A to-do title, or a repeating to-do's title, that does not fit its column answers a 400
that names the field, and nothing is stored (MIP-3511)."""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from origin.models.chat.todo_models import ToDoGroup, ToDoItem, ToDoSchedule
from origin.models.common.team_models import TeamMaster

User = get_user_model()

LIMIT = 512
DAY = date(2026, 3, 4)


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="titles", email="titles@test.com", password="testpass123"
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.team = TeamMaster.objects.create(
            team_name="Titles", team_email="team-titles@test.com", owner=self.user
        )

    def assertTitleRefused(self, response):
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "title must be 512 characters or fewer."})


class TestItemTitle(Base):
    def _create(self, title):
        return self.client.post(
            "/api/v2/todo/items/",
            {"team_id": str(self.team.team_id), "local_date": DAY.isoformat(), "title": title},
            format="json",
        )

    def _item(self):
        group = ToDoGroup.objects.create(team=self.team, user=self.user, local_date=DAY)
        return ToDoItem.objects.create(group=group, title="Original")

    def _patch(self, item, body):
        return self.client.patch(f"/api/v2/todo/items/{item.item_id}/", body, format="json")

    def test_create_over_the_limit_is_refused_and_stores_nothing(self):
        self.assertTitleRefused(self._create("a" * (LIMIT + 1)))
        self.assertFalse(ToDoItem.objects.exists())
        self.assertFalse(ToDoGroup.objects.exists())

    def test_create_at_the_limit_counted_after_stripping(self):
        response = self._create(f"  {'あ' * LIMIT}  ")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["title"], "あ" * LIMIT)

    def test_edit_over_the_limit_is_refused_and_changes_nothing(self):
        item = self._item()
        self.assertTitleRefused(
            self._patch(item, {"title": "a" * (LIMIT + 1), "is_completed": True})
        )
        item.refresh_from_db()
        self.assertEqual(item.title, "Original")
        self.assertFalse(item.is_completed)

    def test_edit_at_the_limit_works(self):
        item = self._item()
        response = self._patch(item, {"title": "a" * LIMIT})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "a" * LIMIT)


class TestScheduleTitle(Base):
    def _create(self, title):
        return self.client.post(
            "/api/v2/todo/schedules/",
            {
                "team_id": str(self.team.team_id),
                "title": title,
                "rrule": "RRULE:FREQ=DAILY",
                "start_date": DAY.isoformat(),
            },
            format="json",
        )

    def _schedule(self):
        return ToDoSchedule.objects.create(
            team=self.team,
            user=self.user,
            title="Original",
            rrule="RRULE:FREQ=DAILY",
            start_date=DAY,
        )

    def _patch(self, schedule, body):
        return self.client.patch(
            f"/api/v2/todo/schedules/{schedule.schedule_id}/", body, format="json"
        )

    def test_create_over_the_limit_is_refused_and_stores_nothing(self):
        self.assertTitleRefused(self._create("a" * (LIMIT + 1)))
        self.assertFalse(ToDoSchedule.objects.exists())

    def test_create_at_the_limit_works(self):
        self.assertEqual(self._create("a" * LIMIT).status_code, 201)

    def test_edit_over_the_limit_is_refused_and_changes_nothing(self):
        schedule = self._schedule()
        self.assertTitleRefused(
            self._patch(schedule, {"title": "a" * (LIMIT + 1), "is_active": False})
        )
        schedule.refresh_from_db()
        self.assertEqual(schedule.title, "Original")
        self.assertTrue(schedule.is_active)

    def test_edit_at_the_limit_works(self):
        schedule = self._schedule()
        self.assertEqual(self._patch(schedule, {"title": "a" * LIMIT}).status_code, 200)
