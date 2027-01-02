"""MIP-1583: six weaknesses of the app's milestone convert and project-move code.

Found while the agent and MCP got the same two operations (MIP-1564): the tool calls the app's own
conversion service and move code, so each weakness was the app's too. One class per item.
"""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Message
from origin.models.common.member_event_models import MemberEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolError
from origin.search_engine.agent.tools.manage_milestone import _parse_fields
from origin.services import member_events
from origin.services.task_card_post import (
    _milestone_card_parts,
    _task_card_parts,
    post_milestone_created_card,
    post_task_created_card,
)
from origin.services.task_milestone_conversion import convert_milestone_to_task
from origin.tests.test_agent_parity_milestones import ToolBase
from origin.views.utils.scope_guards import is_project_member

User = get_user_model()
MILESTONE_URL = "/api/v2/milestone/"
TO_TASK = "/api/v2/milestone/convert-to-task/"


class SubTasksKeptCountsLiveTasks(ToolBase):
    """Item 1: `subTasksKept` is what a person still sees under the task, not the rows."""

    def deleted_world(self):
        m = self.roadmap_milestone()  # First, Second and First's child
        # The app's own delete is the status; a soft-deleted row is what a milestone delete leaves.
        TaskMaster.objects.filter(title="Second").update(is_deleted=True, status="Deleted")
        TaskMaster.objects.filter(title="First's child").update(status="Deleted")
        return m

    def test_the_app_counts_only_the_live_tasks(self):
        m = self.deleted_world()
        res = self.client.post(TO_TASK, {"milestone_id": m.milestone_id}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["subTasksKept"], 1)

    def test_the_tool_says_the_same(self):
        m = self.deleted_world()
        out = self.to_task_tool(m)
        self.assertEqual(out["sub_tasks_kept"], 1)
        self.assertIn("1 task(s) stay under it", out["__summary__"])

    def test_a_deleted_task_still_leaves_the_milestone(self):
        # Only the count changes: every row that cited the milestone lets go of it.
        m = self.deleted_world()
        self.client.post(TO_TASK, {"milestone_id": m.milestone_id}, format="json")
        self.assertFalse(TaskMaster.objects.filter(milestone_id=m.milestone_id).exists())
        self.assertTrue(MilestoneMaster.objects.get(pk=m.pk).is_deleted)

    def test_nothing_deleted_counts_every_task(self):
        m = self.roadmap_milestone()
        res = self.client.post(TO_TASK, {"milestone_id": m.milestone_id}, format="json")
        self.assertEqual(res.data["subTasksKept"], 3)


# --------------------------------------------------------------------------------------------
# item 4: a stale save of a milestone that was just converted, deleted or moved
# --------------------------------------------------------------------------------------------

VIEWS_MEMBER = "origin.views.task.milestone_views.is_project_member"


class StaleSaveTests(ToolBase):
    """The browser's copy of a milestone is a moment old: someone converts it to a task between the
    PATCH's lookup and its write. The save is the whole row, so without a lock on the row it writes
    the stale copy back over the conversion (and `sync_backing_task` makes the task a milestone
    row again). The same request that arrives a moment later is a 404, and so must this one be."""

    def interleaved(self, act):
        """Run `act` once, right after the view has looked the milestone up and before it writes:
        what a second browser tab does in the gap."""
        done = []
        real = is_project_member

        def member(*args, **kwargs):
            if not done:
                done.append(True)
                act()
            return real(*args, **kwargs)

        return mock.patch(VIEWS_MEMBER, side_effect=member)

    def missing(self):
        return self.client.patch(f"{MILESTONE_URL}999999/", {"title": "x"}, format="json")

    def assert_still_a_task(self, m, title="Launch"):
        row = TaskMaster.objects.get(task_id=m.task_id)
        retired = MilestoneMaster.objects.get(pk=m.pk)
        self.assertFalse(row.is_milestone, "the converted task became a milestone again")
        self.assertIsNone(row.milestone_id)
        self.assertEqual(row.title, title)
        self.assertTrue(retired.is_deleted, "the retired milestone was revived")
        self.assertIsNone(retired.task_id)
        self.assertEqual(retired.converted_to_task_id, row.task_id)

    def test_a_stale_patch_after_a_conversion_is_a_not_found_and_changes_nothing(self):
        for payload in (
            {"title": "stale"},
            {"status": "Closed"},
            {"assignee_ids": []},
            {"description": []},
        ):
            with self.subTest(payload=payload):
                m = self.roadmap_milestone(title=f"Launch {len(payload)}{next(iter(payload))}")
                title = m.title
                with self.interleaved(lambda m=m: convert_milestone_to_task(m.milestone_id)):
                    res = self.client.patch(
                        f"{MILESTONE_URL}{m.milestone_id}/", payload, format="json"
                    )
                gone = self.missing()
                self.assertEqual((res.status_code, res.data), (gone.status_code, gone.data))
                self.assert_still_a_task(m, title)

    def test_two_stale_saves_in_a_row_both_miss(self):
        m = self.roadmap_milestone()
        with self.interleaved(lambda: convert_milestone_to_task(m.milestone_id)):
            first = self.client.patch(f"{MILESTONE_URL}{m.milestone_id}/", {"title": "a"})
        second = self.client.patch(f"{MILESTONE_URL}{m.milestone_id}/", {"title": "b"})
        self.assertEqual((first.status_code, second.status_code), (404, 404))
        self.assert_still_a_task(m)

    def test_a_stale_patch_does_not_write_the_old_project_back_over_a_move(self):
        m = self.roadmap_milestone()
        with self.interleaved(lambda: self.move_tool(m)):
            res = self.client.patch(f"{MILESTONE_URL}{m.milestone_id}/", {"title": "stale"})
        self.assertEqual(res.status_code, 404, res.data)
        moved = MilestoneMaster.objects.get(pk=m.pk)
        self.assertEqual(moved.project_id, self.dest.project_id)
        self.assertEqual(moved.title, "Launch")
        self.assertEqual(TaskMaster.objects.get(task_id=m.task_id).project_id, self.dest.project_id)

    def test_a_patch_that_is_not_stale_still_applies(self):
        m = self.roadmap_milestone()
        res = self.client.patch(f"{MILESTONE_URL}{m.milestone_id}/", {"title": "Renamed"})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(MilestoneMaster.objects.get(pk=m.pk).title, "Renamed")
        self.assertEqual(TaskMaster.objects.get(task_id=m.task_id).title, "Renamed")

    def test_a_stale_assignee_add_or_remove_after_a_conversion_is_a_not_found(self):
        m = self.roadmap_milestone()
        url = f"{MILESTONE_URL}{m.milestone_id}/assignees/"
        with self.interleaved(lambda: convert_milestone_to_task(m.milestone_id)):
            res = self.client.post(url, {"user_id": str(self.owner.id)}, format="json")
        self.assertEqual(res.status_code, 404, res.data)
        self.assert_still_a_task(m)
        self.assertFalse(MilestoneAssignees.objects.filter(milestone=m).exists())

    def test_a_stale_assignee_removal_after_a_conversion_is_a_not_found(self):
        m = self.roadmap_milestone()
        url = f"{MILESTONE_URL}{m.milestone_id}/assignees/{self.alice.id}/"
        with self.interleaved(lambda: convert_milestone_to_task(m.milestone_id)):
            res = self.client.delete(url)
        self.assertEqual(res.status_code, 404, res.data)
        self.assert_still_a_task(m)

    def test_a_stale_delete_after_a_conversion_does_not_delete_the_task_it_became(self):
        m = self.roadmap_milestone()
        with self.interleaved(lambda: convert_milestone_to_task(m.milestone_id)):
            res = self.client.delete(f"{MILESTONE_URL}{m.milestone_id}/")
        # a delete of a retired milestone has always answered as done
        self.assertEqual(res.status_code, 200, res.data)
        row = TaskMaster.objects.get(task_id=m.task_id)
        self.assertFalse(row.is_deleted)
        self.assertNotEqual(row.status, "Deleted")
        self.assertEqual(row.milestone_id, None)

    def test_every_write_takes_the_row_lock(self):
        # The interleaving above proves the answer; this pins the lock itself, which a single
        # thread cannot: a convert or a second save waits on the row until the write commits.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        m = self.roadmap_milestone()
        calls = {
            "patch": lambda: self.client.patch(f"{MILESTONE_URL}{m.milestone_id}/", {"title": "x"}),
            "assignee add": lambda: self.client.post(
                f"{MILESTONE_URL}{m.milestone_id}/assignees/",
                {"user_id": str(self.owner.id)},
                format="json",
            ),
            "assignee remove": lambda: self.client.delete(
                f"{MILESTONE_URL}{m.milestone_id}/assignees/{self.bob.id}/"
            ),
            "delete": lambda: self.client.delete(f"{MILESTONE_URL}{m.milestone_id}/"),
        }
        for name, call in calls.items():
            with self.subTest(call=name), CaptureQueriesContext(connection) as queries:
                self.assertEqual(call().status_code, 200)
            locked = [
                q["sql"]
                for q in queries
                if "FOR UPDATE" in q["sql"] and "origin_milestonemaster" in q["sql"]
            ]
            self.assertTrue(locked, f"{name} did not lock the milestone row")


# --------------------------------------------------------------------------------------------
# item 5: the project chat's card after the app's own conversion
# --------------------------------------------------------------------------------------------


class CardAfterConversionTests(ToolBase):
    """The app rewrites a task's card itself after an edit, but not after a conversion (the
    browser never calls `updateTaskCard` for it), so the chat kept the card of what the row
    used to be. The server rewrites it, as it does for a write that has no browser."""

    def card(self, task_id):
        return Message.objects.get(task_id=task_id, is_thread_reply=False)

    def test_a_task_converted_to_a_milestone_gets_a_milestone_card(self):
        root = self.task("Plan the launch")
        post_task_created_card(root, actor_id=str(self.owner.id))
        before = self.card(root.task_id)
        self.assertIsNone(before.edited_at)

        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                "/api/v2/task/convert-to-milestone/", {"task_id": root.task_id}, format="json"
            )
        self.assertEqual(res.status_code, 200, res.data)

        card = self.card(root.task_id)
        self.assertIsNotNone(card.edited_at, "the card was left as the task's")
        milestone = MilestoneMaster.objects.get(task_id=root.task_id)
        body, body_text, _ = _milestone_card_parts(milestone)
        self.assertEqual((card.body, card.body_text), (body, body_text))
        self.assertNotEqual(card.body, before.body)

    def test_a_milestone_converted_to_a_task_gets_a_task_card(self):
        m = self.roadmap_milestone()
        post_milestone_created_card(m, actor_id=str(self.owner.id))
        before = self.card(m.task_id)

        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(TO_TASK, {"milestone_id": m.milestone_id}, format="json")
        self.assertEqual(res.status_code, 200, res.data)

        card = self.card(m.task_id)
        self.assertIsNotNone(card.edited_at, "the card was left as the milestone's")
        body, body_text, _ = _task_card_parts(TaskMaster.objects.get(task_id=m.task_id))
        self.assertEqual((card.body, card.body_text), (body, body_text))
        self.assertNotEqual(card.body, before.body)

    def test_a_task_with_no_card_gets_none_made(self):
        # A refresh rewrites a card that is there; it never makes one.
        root = self.task("No card")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                "/api/v2/task/convert-to-milestone/", {"task_id": root.task_id}, format="json"
            )
        self.assertFalse(Message.objects.filter(task_id=root.task_id).exists())


# --------------------------------------------------------------------------------------------
# item 6: the marker of a milestone-to-task conversion names the task
# --------------------------------------------------------------------------------------------


class UseMarkerOfAConversionTests(ToolBase):
    """`member_events.subjects` notes which item an AI app changed ("changed in your AI app"). The
    milestone a `convert` was asked about is retired by it: the item that changed is the task."""

    def test_converting_a_milestone_marks_the_task_it_became(self):
        m = self.roadmap_milestone()
        self.to_task_tool(m)
        args = {"action": "convert", "milestone_id": m.milestone_id}
        self.assertEqual(
            member_events.subjects("manage_milestone", args), [("task", str(m.task_id))]
        )

    def test_converting_a_task_still_marks_the_task(self):
        t = self.task("Plan")
        self.to_milestone_tool(t)
        self.assertEqual(
            member_events.subjects("manage_milestone", {"action": "convert", "task_id": t.task_id}),
            [("task", str(t.task_id))],
        )

    def test_an_update_of_a_live_milestone_still_marks_the_milestone(self):
        m = self.roadmap_milestone()
        self.assertEqual(
            member_events.subjects(
                "manage_milestone", {"action": "update", "milestone_id": m.milestone_id}
            ),
            [("milestone", str(m.milestone_id))],
        )

    def test_a_convert_of_a_milestone_that_was_not_converted_marks_nothing_wrong(self):
        # `record_call` only runs after a success; with no conversion on record the milestone id
        # is all there is to name.
        m = self.roadmap_milestone()
        self.assertEqual(
            member_events.subjects(
                "manage_milestone", {"action": "convert", "milestone_id": m.milestone_id}
            ),
            [("milestone", str(m.milestone_id))],
        )

    def test_the_marker_is_written_for_the_task(self):
        m = self.roadmap_milestone()
        self.to_task_tool(m)
        member_events.record_call(
            user=User.objects.get(pk=self.owner.pk),
            team_id=str(self.team.team_id),
            tool_name="manage_milestone",
            write=True,
            args={"action": "convert", "milestone_id": m.milestone_id},
        )
        rows = list(
            MemberEvent.objects.filter(user=self.owner).values_list("object_type", "object_id")
        )
        self.assertEqual(rows, [("task", str(m.task_id))])


# --------------------------------------------------------------------------------------------
# item 2: a move re-checks the people already assigned against the destination
# --------------------------------------------------------------------------------------------


class MoveRechecksAssigneesTests(ToolBase):
    """An assignee reads the task (`can_access_task`), so a task that moves to a project its
    assignee is not on, and whose team they are not on, would stay open to them. The move judges
    the people who are ALREADY on the milestone and its tasks by the bar assigning someone there
    uses: a member of the destination project or of its team (`may_name_person`). A same-team
    move is not newly refused."""

    def elsewhere(self):
        """A project of a team that only the owner is on."""
        team = TeamMaster.objects.create(
            team_name="Elsewhere", team_email="else@test.com", owner=self.owner
        )
        project = ProjectMaster.objects.create(
            team=team,
            project_name="Elsewhere",
            code="ELS",
            owner=self.owner,
            project_system_user=self.owner,
        )
        ProjectMembers.objects.create(team=team, project=project, attendee=self.owner)
        return project

    def own(self, m):
        """The milestone's people and its tasks' assignee are the owner's: nobody to refuse."""
        MilestoneAssignees.objects.filter(milestone=m).delete()
        MilestoneAssignees.objects.create(milestone=m, team=self.team, user=self.owner)
        TaskMaster.objects.filter(milestone=m).update(assignee=self.owner)

    def patch(self, m, **body):
        return self.client.patch(f"{MILESTONE_URL}{m.milestone_id}/", body, format="json")

    def assert_not_moved(self, m):
        self.assertEqual(MilestoneMaster.objects.get(pk=m.pk).project_id, self.project.project_id)
        self.assertEqual(
            set(TaskMaster.objects.filter(milestone=m).values_list("project_id", flat=True)),
            {self.project.project_id},
        )

    def test_a_milestone_assignee_who_is_not_on_the_destination_refuses_the_move(self):
        m = self.roadmap_milestone()  # alice
        res = self.patch(m, project_id=self.elsewhere().project_id)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["code"], "assignee_not_on_destination")
        self.assertIn("Nothing was changed", res.data["error"])
        self.assert_not_moved(m)
        self.assertEqual(MilestoneAssignees.objects.filter(milestone=m).count(), 1)

    def test_a_task_assignee_who_is_not_on_the_destination_refuses_the_move(self):
        m = self.roadmap_milestone()
        self.own(m)
        TaskMaster.objects.filter(title="Second").update(assignee=self.alice)
        res = self.patch(m, project_id=self.elsewhere().project_id)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["code"], "assignee_not_on_destination")
        second = TaskMaster.objects.get(title="Second")
        self.assertIn(second.display_id, res.data["error"])  # the tasks are named by their ids
        self.assert_not_moved(m)

    def test_a_deleted_task_does_not_block_the_move(self):
        m = self.roadmap_milestone()
        self.own(m)
        TaskMaster.objects.filter(title="Second").update(
            assignee=self.alice, is_deleted=True, status="Deleted"
        )
        TaskMaster.objects.filter(title="First's child").update(
            assignee=self.alice, status="Deleted"
        )
        res = self.patch(m, project_id=self.elsewhere().project_id)
        self.assertEqual(res.status_code, 200, res.data)

    def test_the_assignees_the_same_save_sets_are_the_ones_judged(self):
        m = self.roadmap_milestone()  # alice, and tasks of alice
        TaskMaster.objects.filter(milestone=m).update(assignee=self.owner)
        elsewhere = self.elsewhere()
        # keeping an outsider in the new list does not get past it
        kept = self.patch(m, project_id=elsewhere.project_id, assignee_ids=[str(self.alice.id)])
        self.assertEqual(kept.status_code, 400, kept.data)
        # replacing them with someone who can be on it does
        moved = self.patch(m, project_id=elsewhere.project_id, assignee_ids=[str(self.owner.id)])
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual(
            set(MilestoneAssignees.objects.filter(milestone=m).values_list("user_id", flat=True)),
            {self.owner.id},
        )
        self.assertEqual(
            set(TaskMaster.objects.filter(milestone=m).values_list("project_id", flat=True)),
            {elsewhere.project_id},
        )

    def test_a_same_team_move_is_not_newly_refused(self):
        # bob is on the team but not on DST: assigned there is allowed, as creating a task there is
        m = self.roadmap_milestone()
        MilestoneAssignees.objects.filter(milestone=m).update(user=self.bob)
        res = self.patch(m, project_id=self.dest.project_id)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(MilestoneAssignees.objects.filter(milestone=m).count(), 1)

    def test_a_save_that_is_not_a_move_does_not_judge_anybody(self):
        m = self.roadmap_milestone()
        res = self.patch(m, title="Renamed", project_id=self.project.project_id)
        self.assertEqual(res.status_code, 200, res.data)

    def test_nobody_is_assigned_anywhere_without_assignees(self):
        m = self.roadmap_milestone()
        MilestoneAssignees.objects.filter(milestone=m).delete()
        TaskMaster.objects.filter(milestone=m).update(assignee=None)
        res = self.patch(m, project_id=self.elsewhere().project_id)
        self.assertEqual(res.status_code, 200, res.data)


# --------------------------------------------------------------------------------------------
# the agent's and MCP's `manage_milestone` update: the same two gates as the PATCH
# --------------------------------------------------------------------------------------------

TOOL_PARSE = "origin.search_engine.agent.tools.manage_milestone._parse_fields"


class ToolMoveRechecksAssigneesTests(ToolBase):
    """The tool only moves inside the caller's team, so the person it refuses is one who has left
    the team and is still assigned: not on the destination project, nor on its team."""

    def leaver(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.bob).update(is_deleted=True)

    def bobs_milestone(self, *args):
        m = self.roadmap_milestone(*args)
        MilestoneAssignees.objects.filter(milestone=m).update(user=self.bob)
        return m

    def test_the_tool_and_the_app_refuse_the_same_move_for_the_same_reason(self):
        self.leaver()
        app_m, tool_m = self.bobs_milestone("Launch a"), self.bobs_milestone("Launch b")
        app = self.client.patch(
            f"{MILESTONE_URL}{app_m.milestone_id}/", {"project_id": self.dest.project_id}
        )
        with self.assertRaises(ToolError) as caught:
            self.move_tool(tool_m)
        self.assertEqual(app.status_code, 400, app.data)
        self.assertEqual(
            str(caught.exception).replace("b", "a"), app.data["error"].replace("b", "a")
        )
        for m in (app_m, tool_m):
            self.assertEqual(
                MilestoneMaster.objects.get(pk=m.pk).project_id, self.project.project_id
            )

    def test_the_tool_names_the_way_out_and_changes_nothing(self):
        self.leaver()
        m = self.bobs_milestone()
        with self.assertRaises(ToolError) as caught:
            self.move_tool(m)
        text = str(caught.exception)
        self.assertIn("Reassign them first", text)
        self.assertTrue(text.endswith("Nothing was changed."))
        self.assertEqual(TaskMaster.objects.get(title="First").project_id, self.project.project_id)

    def test_replacing_them_in_the_same_call_moves(self):
        self.leaver()
        m = self.bobs_milestone()
        TaskMaster.objects.filter(milestone=m).update(assignee=self.owner)
        out = self.move_tool(m, assignee_ids=[str(self.owner.id)])
        self.assertEqual(out["project_id"], self.dest.project_id)

    def test_a_move_inside_a_team_with_everyone_on_it_is_not_newly_refused(self):
        m = self.bobs_milestone()  # bob is on the team, not on DST
        self.assertEqual(self.move_tool(m)["project_id"], self.dest.project_id)


class ToolStaleUpdateTests(ToolBase):
    """The tool locked the row for a MOVE only; every update does now, as the app's writes do."""

    def convert_during(self, m):
        done = []
        real = _parse_fields

        def parse(*args, **kwargs):
            out = real(*args, **kwargs)
            if not done:
                done.append(True)
                convert_milestone_to_task(m.milestone_id)
            return out

        return mock.patch(TOOL_PARSE, side_effect=parse)

    def test_an_update_after_a_conversion_is_refused_and_changes_nothing(self):
        m = self.roadmap_milestone()
        with self.convert_during(m), self.assertRaises(ToolError) as caught:
            self.call({"action": "update", "milestone_id": m.milestone_id, "title": "stale"})
        self.assertIn("was changed while this was being applied", str(caught.exception))
        row = TaskMaster.objects.get(task_id=m.task_id)
        self.assertFalse(row.is_milestone)
        self.assertEqual(row.title, "Launch")
        self.assertTrue(MilestoneMaster.objects.get(pk=m.pk).is_deleted)

    def test_an_update_that_is_not_stale_still_applies(self):
        m = self.roadmap_milestone()
        out = self.call({"action": "update", "milestone_id": m.milestone_id, "title": "Renamed"})
        self.assertEqual(out["changed_fields"], ["title"])
        self.assertEqual(MilestoneMaster.objects.get(pk=m.pk).title, "Renamed")
