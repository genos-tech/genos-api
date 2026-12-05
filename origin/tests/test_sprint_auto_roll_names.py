"""The auto-roller and auto sprint names (MIP-2782).

The roller filled any cadence slot whose exact start date was free, so a sprint extended by hand
got a second sprint created inside it. And an auto name was written once, so after dates moved two
live sprints could both be called "Sprint 18 (2026)".
"""

from datetime import date, timedelta

from origin.models.project.prj_models import ProjectMaster
from origin.models.task.sprint_models import Sprint, SprintConfig
from origin.services.sprint_manage import update_sprint
from origin.tests.test_base import BaseAPITestCase
from origin.views.task.sprint_views import _ensure_upcoming_sprints


class SprintRollerTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Roller", owner=self.user
        )
        Sprint.objects.filter(project=self.project).delete()
        SprintConfig.objects.filter(project=self.project).delete()
        self.today = date.today()
        self.config = SprintConfig.objects.create(
            team=self.team,
            project=self.project,
            duration_days=14,
            anchor_date=self.today,
            upcoming_horizon=3,
        )
        self.seq = 0

    def sprint(self, name, start, days=14, auto=False, **extra):
        self.seq += 1
        return Sprint.objects.create(
            team=self.team,
            project=self.project,
            name=name,
            sequence_number=self.seq,
            start_date=start,
            end_date=start + timedelta(days=days - 1),
            is_auto_generated=auto,
            **extra,
        )

    def roll(self):
        _ensure_upcoming_sprints(self.project, self.config)
        return list(
            Sprint.objects.filter(project=self.project, is_deleted=False).order_by("start_date")
        )

    def assert_no_overlap(self, sprints):
        for before, after in zip(sprints, sprints[1:]):
            self.assertLess(before.end_date, after.start_date, (before.name, after.name))

    def test_an_extended_sprint_covering_the_next_cycle_is_not_overlapped(self):
        extended = self.sprint("Long one", self.today, days=28)

        sprints = self.roll()

        self.assert_no_overlap(sprints)
        self.assertEqual(sprints[0].pk, extended.pk)
        self.assertEqual(sprints[1].start_date, self.today + timedelta(days=28))

    def test_an_off_cadence_sprint_is_not_overlapped_either(self):
        self.sprint("Hotfix week", self.today + timedelta(days=18), days=7)

        sprints = self.roll()

        self.assert_no_overlap(sprints)
        self.assertEqual(len(sprints), 3)

    def test_a_sprint_that_never_ends_stops_the_roller(self):
        forever = self.sprint("Forever", self.today, days=1)
        Sprint.objects.filter(pk=forever.pk).update(end_date=date.max)

        self.assertEqual([s.pk for s in self.roll()], [forever.pk])

    def test_auto_names_follow_year_and_order_after_a_date_shift(self):
        year = self.today.year + 1
        first = self.sprint(f"Sprint 18 ({year - 1})", date(year, 1, 11), auto=True)
        second = self.sprint(f"Sprint 1 ({year})", date(year, 1, 25), auto=True)
        third = self.sprint(f"Sprint 4 ({year})", date(year, 2, 8), auto=True)
        self.config.upcoming_horizon = 1

        self.roll()

        names = [Sprint.objects.get(pk=s.pk).name for s in (first, second, third)]
        self.assertEqual(names, [f"Sprint {n} ({year})" for n in (1, 2, 3)])

    def test_names_somebody_chose_are_kept_and_never_duplicated(self):
        year = self.today.year + 1
        by_hand = self.sprint(f"Sprint 2 ({year})", date(year, 3, 1))
        renamed = self.sprint("Launch", date(year, 1, 1), auto=True)
        auto = self.sprint(f"Sprint 9 ({year})", date(year, 2, 1), auto=True)
        gone = self.sprint(f"Sprint 7 ({year})", date(year, 4, 1), auto=True, is_deleted=True)
        self.config.upcoming_horizon = 1

        self.roll()

        names = {s.pk: s.name for s in Sprint.objects.filter(project=self.project)}
        self.assertEqual(names[by_hand.pk], f"Sprint 2 ({year})")
        self.assertEqual(names[renamed.pk], "Launch")
        # Second of the year, and "Sprint 2" is taken.
        self.assertEqual(names[auto.pk], f"Sprint 3 ({year})")
        self.assertEqual(names[gone.pk], f"Sprint 7 ({year})")

    def test_a_sprint_ending_just_before_the_last_date_does_not_break_the_roller(self):
        sprint = self.sprint("Far", self.today, days=1)
        Sprint.objects.filter(pk=sprint.pk).update(end_date=date.max - timedelta(days=28))

        self.assertIn(len(self.roll()), (1, 2))

    def test_a_name_given_in_the_app_stays_even_in_the_auto_shape(self):
        auto = self.sprint(f"Sprint 1 ({self.today.year})", self.today, auto=True)
        mine = f"Sprint 7 ({self.today.year + 3})"

        update_sprint(auto, name=mine)
        self.roll()

        self.assertEqual(Sprint.objects.get(pk=auto.pk).name, mine)

    def test_names_are_fixed_with_auto_roll_off_and_nothing_is_created(self):
        auto = self.sprint(f"Sprint 9 ({self.today.year})", self.today, auto=True)
        self.config.auto_roll = False
        self.config.save()

        sprints = self.roll()

        self.assertEqual([s.pk for s in sprints], [auto.pk])
        self.assertEqual(sprints[0].name, f"Sprint 1 ({self.today.year})")

    def test_a_second_run_changes_nothing(self):
        self.roll()
        Sprint.objects.filter(project=self.project).update(name=f"Sprint 18 ({self.today.year})")

        sprints = self.roll()

        names = [s.name for s in sprints]
        self.assertEqual(len(set(names)), len(names), names)
        stamps = [s.ts_updated_at for s in sprints]
        self.assertEqual([s.ts_updated_at for s in self.roll()], stamps)
