"""Tests for the BAU Wave-1 organize tools (`update_tasks_bulk`,
`list_task_dependencies`) and the composite tools' friendly-argument
enrichment in the controller.

`update_tasks_bulk` contract:
  * validate-all-then-apply-all — ONE bad entry (unknown task, bad
    enum/date, missing rationale, foreign team, no changes) fails the
    whole batch with zero writes;
  * per-task diff semantics match `update_task` (no-op fields skipped,
    unchanged tasks reported in `noops`);
  * "Deleted" is not an accepted status;
  * due_date '' clears;
  * `assignee_id` assigns on the `assign_task` guard (teammate or project
    guest), '' clears, a milestone's backing row is refused, and an
    unchanged assignee is a no-op that writes no history (MIP-823).

`list_task_dependencies` contract:
  * exactly one of project_id / milestone_id;
  * membership required (same posture as list_tasks);
  * milestone scope uses the same task-set predicate as the UI rollup.

Friendly-argument enrichment (`_friendly_arguments` nested pass):
  * update_tasks_bulk rows gain display_id / title / current snapshot;
  * a milestone move is labelled on both sides, for update_task too, and
    `milestone_id: ''` (detach) stays '' so the card can say "removed";
  * create_task_plan assignee UUIDs become usernames;
  * the input dicts the caller passed are not mutated (the persisted
    arguments_json must stay raw for the resume path).
"""

from datetime import date

from django.contrib.auth import get_user_model

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent import controller
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.search_engine.agent.tools.list_task_dependencies import LIST_TASK_DEPENDENCIES
from origin.search_engine.agent.tools.update_tasks_bulk import UPDATE_TASKS_BULK
from origin.services.milestone_service import ensure_backing_task

from .test_base import BaseAPITestCase


class OrganizeToolsTestBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Website Redesign",
            code="WRD",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        self.task_a = self._task("Design review", priority="Normal")
        self.task_b = self._task("Implementation", priority="Normal", due_date=date(2026, 8, 1))

    def _task(self, title, **kwargs):
        return TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            title=title,
            status=kwargs.pop("status", "Open"),
            **kwargs,
        )


class UpdateTasksBulkTests(OrganizeToolsTestBase):
    def test_happy_path_diffs_noops_and_clear(self):
        out = UPDATE_TASKS_BULK.run(
            {
                "updates": [
                    {
                        "task_id": self.task_a.task_id,
                        "priority": "Critical",
                        "due_date": "2026-07-20",
                        "rationale": "Blocks implementation.",
                    },
                    {
                        "task_id": self.task_b.task_id,
                        "priority": "Normal",  # already Normal → no-op
                        "due_date": "",  # clears
                        "rationale": "Due date moves to after the review.",
                    },
                ]
            },
            self.ctx,
        )
        self.task_a.refresh_from_db()
        self.task_b.refresh_from_db()
        self.assertEqual(self.task_a.priority, "Critical")
        self.assertEqual(str(self.task_a.due_date), "2026-07-20")
        self.assertIsNone(self.task_b.due_date)
        by_id = {row["task_id"]: row for row in out["updated"]}
        self.assertEqual(
            set(by_id[self.task_a.task_id]["changed_fields"]), {"priority", "due_date"}
        )
        # b's priority was a no-op but its due_date cleared → still "updated".
        self.assertEqual(by_id[self.task_b.task_id]["changed_fields"], ["due_date(cleared)"])
        self.assertEqual(out["noops"], [])
        self.assertIn("Updated 2 task(s)", out["__summary__"])

    def test_pure_noop_row_lands_in_noops(self):
        out = UPDATE_TASKS_BULK.run(
            {
                "updates": [
                    {
                        "task_id": self.task_a.task_id,
                        "priority": "Normal",  # unchanged
                        "rationale": "No real change.",
                    }
                ]
            },
            self.ctx,
        )
        self.assertEqual(out["updated"], [])
        self.assertEqual(out["noops"], [self.task_a.task_id])

    def test_one_bad_row_rejects_the_whole_batch(self):
        with self.assertRaises(ToolError) as caught:
            UPDATE_TASKS_BULK.run(
                {
                    "updates": [
                        {
                            "task_id": self.task_a.task_id,
                            "priority": "Critical",
                            "rationale": "Fine row.",
                        },
                        {
                            "task_id": self.task_b.task_id,
                            "priority": "Urgent",  # invalid enum
                            "due_date": "someday",  # invalid date
                            "rationale": "",  # missing
                        },
                        {"task_id": 999999, "priority": "Low", "rationale": "Ghost."},
                    ]
                },
                self.ctx,
            )
        msg = str(caught.exception)
        self.assertIn("nothing was applied", msg)
        self.assertIn("updates[1]: `priority`", msg)
        self.assertIn("updates[1]: `due_date`", msg)
        self.assertIn("updates[1]: `rationale` is required", msg)
        self.assertIn("updates[2]: task 999999 not found", msg)
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.priority, "Normal")  # untouched

    def test_deleted_status_not_accepted(self):
        with self.assertRaises(ToolError) as caught:
            UPDATE_TASKS_BULK.run(
                {
                    "updates": [
                        {
                            "task_id": self.task_a.task_id,
                            "status": "Deleted",
                            "rationale": "Nope.",
                        }
                    ]
                },
                self.ctx,
            )
        self.assertIn("`status` must be one of", str(caught.exception))

    def test_foreign_team_and_non_member_denied(self):
        ctx2 = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user2.id))
        with self.assertRaisesMessage(ToolError, f"task {self.task_a.task_id} not found."):
            UPDATE_TASKS_BULK.run(
                {
                    "updates": [
                        {
                            "task_id": self.task_a.task_id,
                            "priority": "Low",
                            "rationale": "Not mine.",
                        }
                    ]
                },
                ctx2,
            )
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.priority, "Normal")

    def test_duplicate_task_ids_rejected(self):
        with self.assertRaisesMessage(ToolError, "duplicate task_id"):
            UPDATE_TASKS_BULK.run(
                {
                    "updates": [
                        {"task_id": self.task_a.task_id, "priority": "Low", "rationale": "r"},
                        {"task_id": self.task_a.task_id, "priority": "High", "rationale": "r"},
                    ]
                },
                self.ctx,
            )


class UpdateTasksBulkAssigneeTests(OrganizeToolsTestBase):
    def _assign(self, *rows, ctx=None):
        return UPDATE_TASKS_BULK.run(
            {"updates": [{"rationale": "Hand the work to its owner.", **row} for row in rows]},
            ctx or self.ctx,
        )

    def _history(self, task):
        return TaskActivity.objects.filter(task=task, action_type=TaskActivityActionType.ASSIGNEE)

    def test_assigns_several_tasks_and_records_history(self):
        out = self._assign(
            {"task_id": self.task_a.task_id, "assignee_id": str(self.user2.id)},
            {
                "task_id": self.task_b.task_id,
                "assignee_id": str(self.user2.id).upper(),  # spelling is normalised
            },
        )
        self.task_a.refresh_from_db()
        self.task_b.refresh_from_db()
        self.assertEqual(self.task_a.assignee_id, self.user2.id)
        self.assertEqual(self.task_b.assignee_id, self.user2.id)
        self.assertEqual([r["changed_fields"] for r in out["updated"]], [["assignee_id"]] * 2)
        self.assertEqual(self._history(self.task_a).count(), 1)

    def test_empty_string_unassigns(self):
        self.task_a.assignee_id = self.user2.id
        self.task_a.save()
        out = self._assign({"task_id": self.task_a.task_id, "assignee_id": ""})
        self.task_a.refresh_from_db()
        self.assertIsNone(self.task_a.assignee_id)
        self.assertEqual(out["updated"][0]["changed_fields"], ["assignee_id(cleared)"])
        self.assertIn("1 assignee_id", out["__summary__"])

    def test_unchanged_assignee_is_a_noop_and_writes_no_history(self):
        self.task_a.assignee_id = self.user2.id
        self.task_a.save()
        before = self._history(self.task_a).count()
        stamp = TaskMaster.objects.get(pk=self.task_a.pk).ts_updated_at
        out = self._assign(
            {"task_id": self.task_a.task_id, "assignee_id": str(self.user2.id)},
            # clearing an already-empty assignee is a no-op too
            {"task_id": self.task_b.task_id, "assignee_id": ""},
        )
        self.assertEqual(out["updated"], [])
        self.assertEqual(sorted(out["noops"]), sorted([self.task_a.task_id, self.task_b.task_id]))
        self.assertEqual(self._history(self.task_a).count(), before)
        self.assertEqual(TaskMaster.objects.get(pk=self.task_a.pk).ts_updated_at, stamp)

    def test_assignee_beside_other_fields(self):
        out = self._assign(
            {"task_id": self.task_a.task_id, "priority": "High", "assignee_id": str(self.user2.id)}
        )
        self.assertEqual(out["updated"][0]["changed_fields"], ["priority", "assignee_id"])

    def test_project_guest_may_be_assigned(self):
        guest = get_user_model().objects.create_user(
            username="guestuser", email="guest@example.com", password="x"
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=guest)
        self._assign({"task_id": self.task_a.task_id, "assignee_id": str(guest.id)})
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.assignee_id, guest.id)

    def test_stranger_and_garbage_reject_the_whole_batch(self):
        stranger = get_user_model().objects.create_user(
            username="stranger", email="stranger@example.com", password="x"
        )
        with self.assertRaises(ToolError) as caught:
            self._assign(
                {"task_id": self.task_a.task_id, "assignee_id": str(self.user2.id)},
                {"task_id": self.task_b.task_id, "assignee_id": str(stranger.id)},
                {"task_id": self.task_b.task_id + 1000, "assignee_id": "nope"},
            )
        msg = str(caught.exception)
        self.assertIn("updates[1]: User", msg)
        self.assertIn("not an active member", msg)
        self.task_a.refresh_from_db()
        self.assertIsNone(self.task_a.assignee_id)  # nothing applied

    def test_garbage_id_is_named(self):
        with self.assertRaisesMessage(ToolError, "`assignee_id` must be a user id"):
            self._assign({"task_id": self.task_a.task_id, "assignee_id": "nope"})

    def test_a_milestones_backing_row_is_refused(self):
        backing = ensure_backing_task(
            MilestoneMaster.objects.create(
                team=self.team, project=self.project, reporter=self.user, title="M"
            )
        )
        with self.assertRaisesMessage(ToolError, "milestone's backing task"):
            self._assign(
                {"task_id": self.task_a.task_id, "assignee_id": str(self.user2.id)},
                {"task_id": backing.task_id, "assignee_id": str(self.user2.id)},
            )
        self.task_a.refresh_from_db()
        self.assertIsNone(self.task_a.assignee_id)

    def test_a_deleted_account_is_refused(self):
        self.user2.is_deleted = True
        self.user2.save()
        with self.assertRaisesMessage(ToolError, "has been deleted"):
            self._assign({"task_id": self.task_a.task_id, "assignee_id": str(self.user2.id)})

    def test_approval_card_labels_proposed_and_current_assignee(self):
        self.task_a.assignee_id = self.user.id
        self.task_a.save()
        raw = {
            "updates": [
                {
                    "task_id": self.task_a.task_id,
                    "assignee_id": str(self.user2.id),
                    "rationale": "Hand over.",
                }
            ]
        }
        out = controller._friendly_arguments(raw, "update_tasks_bulk", ctx=self.ctx)
        row = out["updates"][0]
        self.assertEqual(row["assignee_id"], "otheruser")
        self.assertEqual(row["current"]["assignee_id"], "testuser")
        self.assertEqual(raw["updates"][0]["assignee_id"], str(self.user2.id))  # raw untouched

    def test_plan_card_labels_the_default_assignee(self):
        out = controller._friendly_arguments(
            {"project_id": self.project.project_id, "default_assignee_id": str(self.user2.id)},
            "create_task_plan",
            ctx=self.ctx,
        )
        self.assertEqual(out["default_assignee_id"], "otheruser")


class ListTaskDependenciesTests(OrganizeToolsTestBase):
    def setUp(self):
        super().setUp()
        self.milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title="v1.0"
        )
        backing = ensure_backing_task(self.milestone)
        for t in (self.task_a, self.task_b):
            t.milestone = self.milestone
            t.parent_task_id = backing.task_id
            t.save(update_fields=["milestone", "parent_task_id"])
        self.dep = TaskDependency.objects.create(
            blocker_task=self.task_a,
            blocked_task=self.task_b,
            team=self.team,
            created_by=self.user,
        )
        # An edge in another project the milestone scope must NOT return.
        other_project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Elsewhere",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=other_project, attendee=self.user)
        o1 = TaskMaster.objects.create(
            team=self.team, project=other_project, reporter=self.user, title="O1", status="Open"
        )
        o2 = TaskMaster.objects.create(
            team=self.team, project=other_project, reporter=self.user, title="O2", status="Open"
        )
        TaskDependency.objects.create(
            blocker_task=o1, blocked_task=o2, team=self.team, created_by=self.user
        )

    def test_milestone_scope_returns_only_its_edges(self):
        out = LIST_TASK_DEPENDENCIES.run({"milestone_id": self.milestone.milestone_id}, self.ctx)
        self.assertEqual(len(out["dependencies"]), 1)
        edge = out["dependencies"][0]
        self.assertEqual(edge["blocker_task_id"], self.task_a.task_id)
        self.assertEqual(edge["blocked_task_id"], self.task_b.task_id)
        self.assertEqual(edge["blocker_display_id"], self.task_a.display_id)
        self.assertIn('milestone "v1.0"', out["__summary__"])

    def test_project_scope(self):
        out = LIST_TASK_DEPENDENCIES.run({"project_id": self.project.project_id}, self.ctx)
        blockers = {e["blocker_title"] for e in out["dependencies"]}
        self.assertEqual(blockers, {"Design review"})

    def test_exactly_one_scope_required(self):
        with self.assertRaisesMessage(ToolError, "exactly one"):
            LIST_TASK_DEPENDENCIES.run({}, self.ctx)
        with self.assertRaisesMessage(ToolError, "exactly one"):
            LIST_TASK_DEPENDENCIES.run(
                {"project_id": self.project.project_id, "milestone_id": 1}, self.ctx
            )

    def test_non_member_denied(self):
        ctx2 = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user2.id))
        with self.assertRaisesMessage(ToolError, "not a member"):
            LIST_TASK_DEPENDENCIES.run({"project_id": self.project.project_id}, ctx2)
        with self.assertRaisesMessage(ToolError, "not a member"):
            LIST_TASK_DEPENDENCIES.run({"milestone_id": self.milestone.milestone_id}, ctx2)


class FriendlyArgumentEnrichmentTests(OrganizeToolsTestBase):
    def test_bulk_update_rows_gain_display_id_title_and_current(self):
        raw = {
            "updates": [
                {
                    "task_id": self.task_b.task_id,
                    "priority": "High",
                    "rationale": "Blocked work should start sooner.",
                }
            ]
        }
        out = controller._friendly_arguments(raw, "update_tasks_bulk", ctx=self.ctx)
        row = out["updates"][0]
        self.assertEqual(row["display_id"], self.task_b.display_id)
        self.assertEqual(row["title"], "Implementation")
        self.assertEqual(
            row["current"],
            {
                "priority": "Normal",
                "effort_level": None,
                "status": "Open",
                "due_date": "2026-08-01",
                "start_date": None,
                "tags": [],
                "milestone_id": None,
                "assignee_id": None,
            },
        )
        # Proposed values and task_id survive untouched.
        self.assertEqual(row["priority"], "High")
        self.assertEqual(row["task_id"], self.task_b.task_id)
        # The caller's dict was NOT mutated — resume re-runs from raw args.
        self.assertNotIn("current", raw["updates"][0])

    def _milestone(self, title):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title=title
        )
        ensure_backing_task(milestone)
        return milestone

    def test_bulk_update_rows_label_a_milestone_move_on_both_sides(self):
        v1, v2 = self._milestone("v1.0"), self._milestone("v2.0")
        self.task_a.milestone = v1
        self.task_a.save(update_fields=["milestone"])
        self.task_b.milestone = v1
        self.task_b.save(update_fields=["milestone"])
        task_c = self._task("Docs")
        raw = {
            "updates": [
                {"task_id": self.task_a.task_id, "milestone_id": v2.milestone_id, "rationale": "r"},
                {"task_id": self.task_b.task_id, "milestone_id": "", "rationale": "r"},
                {"task_id": task_c.task_id, "milestone_id": str(v1.milestone_id), "rationale": "r"},
                {"task_id": self.task_a.task_id, "milestone_id": 999999, "rationale": "r"},
            ]
        }
        rows = controller._friendly_arguments(raw, "update_tasks_bulk", ctx=self.ctx)["updates"]
        moves = [(r["current"]["milestone_id"], r["milestone_id"]) for r in rows]
        self.assertEqual(
            moves,
            [
                ("v1.0", "v2.0"),  # between milestones
                ("v1.0", ""),  # detach stays '' — the card renders it as removed
                (None, "v1.0"),  # into one; a string id resolves too
                ("v1.0", 999999),  # an unknown target stays raw, never blank
            ],
        )
        self.assertEqual(raw["updates"][0]["milestone_id"], v2.milestone_id)  # not mutated

    def test_bulk_update_rows_without_a_move_carry_no_proposed_milestone(self):
        raw = {"updates": [{"task_id": self.task_a.task_id, "priority": "High", "rationale": "r"}]}
        row = controller._friendly_arguments(raw, "update_tasks_bulk", ctx=self.ctx)["updates"][0]
        self.assertNotIn("milestone_id", row)
        self.assertIsNone(row["current"]["milestone_id"])

    def test_update_task_milestone_move_gains_the_current_milestone(self):
        v1, v2 = self._milestone("v1.0"), self._milestone("v2.0")
        self.task_a.milestone = v1
        self.task_a.save(update_fields=["milestone"])
        raw = {"task_id": self.task_a.task_id, "milestone_id": v2.milestone_id}
        out = controller._friendly_arguments(raw, "update_task", ctx=self.ctx)
        self.assertEqual(out["task_id"], self.task_a.display_id)
        self.assertEqual(out["milestone_id"], "v2.0")
        self.assertEqual(out["current"], {"milestone_id": "v1.0"})
        self.assertNotIn("current", raw)  # not mutated

        detach = controller._friendly_arguments(
            {"task_id": self.task_a.task_id, "milestone_id": ""}, "update_task", ctx=self.ctx
        )
        self.assertEqual((detach["current"]["milestone_id"], detach["milestone_id"]), ("v1.0", ""))

        into = controller._friendly_arguments(
            {"task_id": self.task_b.task_id, "milestone_id": v1.milestone_id},
            "update_task",
            ctx=self.ctx,
        )
        self.assertEqual((into["current"]["milestone_id"], into["milestone_id"]), (None, "v1.0"))

    def test_update_task_without_a_move_gains_no_current(self):
        out = controller._friendly_arguments(
            {"task_id": self.task_a.task_id, "priority": "High"}, "update_task", ctx=self.ctx
        )
        self.assertNotIn("current", out)

    def test_task_plan_assignees_become_usernames(self):
        raw = {
            "project_id": self.project.project_id,
            "milestone": {"title": "M", "assignee_ids": [str(self.user2.id)]},
            "tasks": [{"title": "T", "assignee_id": str(self.user.id)}],
        }
        out = controller._friendly_arguments(raw, "create_task_plan", ctx=self.ctx)
        self.assertEqual(out["project_id"], "Website Redesign")
        self.assertEqual(out["tasks"][0]["assignee_id"], "testuser")
        self.assertEqual(out["milestone"]["assignee_ids"], ["otheruser"])
        self.assertEqual(raw["tasks"][0]["assignee_id"], str(self.user.id))  # not mutated
