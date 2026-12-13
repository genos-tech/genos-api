"""The demo's seeded sprints hold work whatever hour the workspace is created at."""

from datetime import date, datetime
from datetime import timezone as dt_timezone
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.services.demo_seeder import create_demo_environment

User = get_user_model()


class DemoSprintHoursTests(TestCase):
    def _empty_sprints(self, hour: int, minute: int) -> list:
        # Today's date (the sprint windows use `date.today()`), at a fixed hour.
        now = datetime.combine(date.today(), datetime.min.time(), tzinfo=dt_timezone.utc).replace(
            hour=hour, minute=minute
        )
        user = User.objects.create_user(
            username=f"demo-{hour}-{minute}",
            email=f"demo-{hour}-{minute}@example.com",
            password="x",
        )
        with mock.patch("origin.services.demo_seeder.timezone.now", return_value=now):
            team_id = create_demo_environment(user)["team_id"]
        sprints = Sprint.objects.filter(project__team_id=team_id)
        self.assertTrue(sprints)
        return [
            (s.project.project_name, s.name)
            for s in sprints
            if not TaskMaster.objects.filter(sprint=s).exists()
        ]

    def test_no_sprint_is_empty_at_the_start_of_the_day(self):
        self.assertEqual(self._empty_sprints(0, 5), [])

    def test_no_sprint_is_empty_just_before_15_utc(self):
        self.assertEqual(self._empty_sprints(14, 55), [])

    def test_no_sprint_is_empty_just_after_15_utc(self):
        self.assertEqual(self._empty_sprints(15, 5), [])

    def test_no_sprint_is_empty_at_the_end_of_the_day(self):
        self.assertEqual(self._empty_sprints(23, 55), [])
