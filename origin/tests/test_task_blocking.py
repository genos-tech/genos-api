"""Dependency-driven auto-"Blocked" status (services/task_blocking +
signals/dependency_signals).

Rules under test:
  * dependency added with an open blocker  → blocked task auto-"Blocked"
  * last open blocker cleared (closed / soft-deleted / edge removed)
    → a task sitting at exactly "Blocked" auto-returns to "Open", or to
    "Pending" when the automatic "Blocked" replaced that (MIP-4214)
  * manual statuses are respected: "Blocked" set by hand (no blockers)
    is never touched; a manual WIP override on a dep-blocked task
    survives the unblock event
  * closed tasks are never reopened by gaining a blocker; milestone
    backing rows are never auto-transitioned
  * a blocker REOPENING re-blocks its dependents
"""

from origin.models.project.prj_models import ProjectMaster, ProjectStatus
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskDependency, TaskMaster

from .test_base import BaseAPITestCase


class TaskBlockingAutoStatusTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Blocking Project",
            owner=self.user,
            project_system_user=self.user,
        )
        self.blocker = TaskMaster.objects.create(
            team=self.team, title="Blocker", assignee=self.user, reporter=self.user, status="Open"
        )
        self.task = TaskMaster.objects.create(
            team=self.team, title="Dependent", assignee=self.user, reporter=self.user, status="Open"
        )

    def _dep(self, blocker=None, blocked=None):
        return TaskDependency.objects.create(
            blocker_task=blocker or self.blocker,
            blocked_task=blocked or self.task,
            team=self.team,
            created_by=self.user,
        )

    def _status(self, task):
        task.refresh_from_db()
        return task.status

    # ----- blocking ----------------------------------------------------

    def test_adding_open_blocker_sets_blocked(self):
        self._dep()
        self.assertEqual(self._status(self.task), "Blocked")

    def test_adding_closed_blocker_does_not_block(self):
        self.blocker.status = "Closed"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self._dep()
        self.assertEqual(self._status(self.task), "Open")

    def test_wip_task_gets_blocked_too(self):
        self.task.status = "WIP"
        self.task.save(update_fields=["status", "ts_updated_at"])
        self._dep()
        self.assertEqual(self._status(self.task), "Blocked")

    def test_closed_task_is_never_reopened_by_a_blocker(self):
        self.task.status = "Closed"
        self.task.save(update_fields=["status", "ts_updated_at"])
        self._dep()
        self.assertEqual(self._status(self.task), "Closed")

    def _milestone(self, status="Open"):
        """A milestone + its backing TaskMaster row (is_milestone=True).
        The canonical status is MilestoneMaster.status; the backing row
        mirrors it (what the task table reads)."""
        backing = TaskMaster.objects.create(
            team=self.team,
            title="Milestone backing",
            assignee=self.user,
            reporter=self.user,
            status=status,
            is_milestone=True,
        )
        milestone = MilestoneMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Milestone",
            reporter=self.user,
            task=backing,
            status=status,
        )
        return milestone, backing

    def test_adding_open_blocker_blocks_a_milestone(self):
        # Reverses the old "milestones are skipped" rule (fe request):
        # a milestone blocked by an open task auto-goes "Blocked" on BOTH
        # its own status field and the backing mirror.
        milestone, backing = self._milestone()
        self._dep(blocked=backing)
        milestone.refresh_from_db()
        self.assertEqual(milestone.status, "Blocked")
        self.assertEqual(self._status(backing), "Blocked")

    def test_clearing_last_blocker_reopens_a_milestone(self):
        milestone, backing = self._milestone()
        dep = self._dep(blocked=backing)
        milestone.refresh_from_db()
        self.assertEqual(milestone.status, "Blocked")
        dep.delete()
        milestone.refresh_from_db()
        self.assertEqual(milestone.status, "Open")
        self.assertEqual(self._status(backing), "Open")

    def test_closed_milestone_is_not_auto_blocked(self):
        milestone, backing = self._milestone(status="Closed")
        self._dep(blocked=backing)
        milestone.refresh_from_db()
        self.assertEqual(milestone.status, "Closed")

    # ----- unblocking --------------------------------------------------

    def test_closing_blocker_reverts_to_open(self):
        self._dep()
        self.assertEqual(self._status(self.task), "Blocked")
        self.blocker.status = "Closed"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Open")

    def test_soft_deleting_blocker_reverts_to_open(self):
        self._dep()
        self.blocker.is_deleted = True
        self.blocker.save(update_fields=["is_deleted", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Open")

    def test_removing_dependency_reverts_to_open(self):
        dep = self._dep()
        dep.delete()
        self.assertEqual(self._status(self.task), "Open")

    def test_stays_blocked_until_last_open_blocker_clears(self):
        blocker2 = TaskMaster.objects.create(
            team=self.team, title="Blocker 2", assignee=self.user, reporter=self.user, status="Open"
        )
        self._dep()
        self._dep(blocker=blocker2)
        self.blocker.status = "Closed"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Blocked")
        blocker2.status = "Closed"
        blocker2.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Open")

    def test_reopening_blocker_re_blocks_dependent(self):
        self._dep()
        self.blocker.status = "Closed"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Open")
        self.blocker.status = "Open"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Blocked")

    # ----- manual-status respect ---------------------------------------

    def test_manually_blocked_task_without_blockers_is_untouched(self):
        # Blocked for a non-task reason (e.g. staffing). No dependency
        # events reference this task, so the automation must never
        # flip it back.
        self.task.status = "Blocked"
        self.task.save(update_fields=["status", "ts_updated_at"])
        # Unrelated blocker activity elsewhere.
        other = TaskMaster.objects.create(
            team=self.team, title="Unrelated", assignee=self.user, reporter=self.user, status="Open"
        )
        self._dep(blocked=other)
        self.blocker.status = "Closed"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "Blocked")

    def test_manual_wip_override_survives_unblock(self):
        # User forces a dep-blocked task to WIP; when the blocker later
        # closes, the auto-revert targets only status == "Blocked", so
        # the manual override stands.
        self._dep()
        self.assertEqual(self._status(self.task), "Blocked")
        self.task.refresh_from_db()
        self.task.status = "WIP"
        self.task.save(update_fields=["status", "ts_updated_at"])
        self.blocker.status = "Closed"
        self.blocker.save(update_fields=["status", "ts_updated_at"])
        self.assertEqual(self._status(self.task), "WIP")

    # ----- what an unblocked task returns to (MIP-4214) -----------------

    def _set(self, task, status, custom=None):
        task.refresh_from_db()
        task.status = status
        task.custom_status = custom
        task.save(update_fields=["status", "custom_status", "ts_updated_at"])

    def _in_project(self):
        self.task.project = self.project
        self.task.save(update_fields=["project", "ts_updated_at"])

    def _named(self, category, name, project=None):
        return ProjectStatus.objects.create(
            team=self.team, project=project or self.project, name=name, category=category
        )

    def _block_then_close(self):
        self._dep()
        self.assertEqual(self._status(self.task), "Blocked")
        self._set(self.blocker, "Closed")
        self.task.refresh_from_db()
        return self.task.status, self.task.custom_status_id

    def test_a_pending_task_comes_back_as_pending(self):
        self._set(self.task, "Pending")
        self.assertEqual(self._block_then_close(), ("Pending", None))

    def test_a_pending_task_comes_back_when_the_link_is_removed(self):
        self._set(self.task, "Pending")
        self._dep().delete()
        self.assertEqual(self._status(self.task), "Pending")

    def test_a_pending_task_comes_back_after_a_second_block(self):
        self._set(self.task, "Pending")
        self._block_then_close()
        self._set(self.blocker, "Open")
        self.assertEqual(self._status(self.task), "Blocked")
        self._set(self.blocker, "Closed")
        self.assertEqual(self._status(self.task), "Pending")

    def test_the_project_name_comes_back_with_its_status(self):
        self._in_project()
        for category, name in (("Pending", "Waiting on Ken"), ("Open", "Ready")):
            custom = self._named(category, name)
            self._set(self.task, category, custom)
            self.assertEqual(self._block_then_close(), (category, custom.status_id))
            TaskDependency.objects.all().delete()
            self._set(self.blocker, "Open")

    def test_a_wip_task_comes_back_as_open_without_a_name(self):
        self._in_project()
        self._set(self.task, "WIP", self._named("WIP", "In Review"))
        self.assertEqual(self._block_then_close(), ("Open", None))

    def test_a_name_deleted_while_blocked_leaves_the_plain_status(self):
        self._in_project()
        custom = self._named("Pending", "Waiting")
        self._set(self.task, "Pending", custom)
        self._dep()
        custom.delete()
        self._set(self.blocker, "Closed")
        self.assertEqual(self._status(self.task), "Pending")

    def test_a_blocked_set_by_hand_afterwards_still_opens(self):
        # Somebody took the status over: the old "Pending" is not brought back.
        self._set(self.task, "Pending")
        self._dep()
        self._set(self.task, "WIP")
        self._set(self.task, "Blocked")
        self._set(self.blocker, "Closed")
        self.assertEqual(self._status(self.task), "Open")

    def test_a_status_set_by_hand_in_between_is_not_overwritten(self):
        self._set(self.task, "Pending")
        self._dep()
        self._set(self.task, "WIP")
        self._set(self.blocker, "Closed")
        self.assertEqual(self._status(self.task), "WIP")

    def test_a_blocked_name_chosen_by_hand_counts_as_a_change_by_hand(self):
        self._in_project()
        self._set(self.task, "Pending")
        self._dep()
        self._set(self.task, "Blocked", self._named("Blocked", "Waiting on a vendor"))
        self._set(self.blocker, "Closed")
        self.assertEqual(self._status(self.task), "Open")

    def test_a_pending_milestone_comes_back_with_its_name(self):
        custom = self._named("Pending", "Waiting on Ken")
        milestone, backing = self._milestone(status="Pending")
        for row in (milestone, backing):
            row.project = self.project
            row.custom_status = custom
            row.save(update_fields=["project", "custom_status", "ts_updated_at"])
        self._dep(blocked=backing).delete()
        for row in (milestone, backing):
            row.refresh_from_db()
            self.assertEqual((row.status, row.custom_status_id), ("Pending", custom.status_id))
