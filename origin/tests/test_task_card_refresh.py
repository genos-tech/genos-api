"""A task's chat card stays current after an edit that had no browser (MIP-1460).

The audit signal schedules a refresh after every write that changes a field the card shows, whoever
made it: the app included (MIP-2483), whose browser rewrite some screens never sent.
"""

from unittest import mock

from origin.middleware.current_user import clear_current_user, set_current_user
from origin.models.chat.unified_models import Message, MessageMention
from origin.models.project.prj_models import ProjectCustomField
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.tools.assign_task import ASSIGN_TASK
from origin.search_engine.agent.tools.manage_milestone import MANAGE_MILESTONE
from origin.search_engine.agent.tools.update_task import UPDATE_TASK
from origin.services import realtime_push, task_card_post
from origin.services.activity_suppression import suppress_task_activity
from origin.services.milestone_manage import delete_milestone
from origin.services.sprint_manage import delete_sprint, update_sprint
from origin.services.task_milestone_conversion import (
    convert_milestone_to_task,
    convert_task_to_milestone,
)
from origin.signals.task_signals import update_tasks_recorded

from .status_reason_support import with_reason
from .test_task_card_post import CardPostBase, _mention_ids, _text


class RefreshBase(CardPostBase):
    def setUp(self):
        super().setUp()
        self.task = self._create(assignee_id=str(self.user2.id), priority="Low")
        self.card = self._card()
        patcher = mock.patch.object(realtime_push, "push_message")
        self.pushed = patcher.start()
        self.addCleanup(patcher.stop)

    def _card(self):
        # The card is the thread root; a comment on the task is a reply carrying the same task id.
        return Message.objects.get(
            channel=self.channel, task_id=self.task.task_id, parent_id__isnull=True
        )

    def _tool(self, tool, **args):
        with self.captureOnCommitCallbacks(execute=True):
            return tool.run({"task_id": self.task.task_id, **with_reason(args), **args}, self.ctx)


class TaskCardRefreshTests(RefreshBase):
    def test_a_status_change_over_mcp_updates_the_card(self):
        self._tool(UPDATE_TASK, status="WIP")

        card = self._card()
        self.assertIn("Status: WIP", _text(card.body))
        self.assertEqual(card.metadata["taskStatus"], "WIP")
        self.assertIsNotNone(card.edited_at)

    def test_the_open_chat_is_told_the_card_changed(self):
        self._tool(UPDATE_TASK, status="WIP")

        self.pushed.assert_called_once()
        message, event = self.pushed.call_args.args
        self.assertEqual((message.id, event), (self.card.id, realtime_push.UPDATED))

    def test_a_reassignment_updates_the_card_and_its_mentions(self):
        self._tool(ASSIGN_TASK, assignee_id=str(self.user.id))

        card = self._card()
        self.assertEqual(_mention_ids(card.body), [str(self.user.id), str(self.user.id)])
        self.assertEqual(
            list(
                MessageMention.objects.filter(message=card).values_list(
                    "mentioned_user_id", flat=True
                )
            ),
            [self.user.id],
        )

    def test_a_new_title_updates_the_heading_and_the_preview_text(self):
        self._tool(UPDATE_TASK, title="Ship it on Friday")

        card = self._card()
        self.assertIn("🧾 Ship it on Friday", _text(card.body))
        self.assertEqual(card.body_text, "Ship it on Friday")

    def test_priority_effort_and_due_date_update_the_card(self):
        self._tool(UPDATE_TASK, priority="Critical", effort_level="High", due_date="2026-12-24")

        text = _text(self._card().body)
        self.assertIn("Priority: Critical", text)
        self.assertIn("Effort: High", text)
        self.assertIn("Due: 📅 2026-12-24", text)

    def test_the_cards_other_metadata_is_kept(self):
        Message.objects.filter(pk=self.card.pk).update(
            metadata={**self.card.metadata, "fromBrowser": True}
        )

        self._tool(UPDATE_TASK, status="WIP")

        self.assertTrue(self._card().metadata["fromBrowser"])

    def _save(self, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            task = TaskMaster.objects.get(pk=self.task.pk)
            for name, value in fields.items():
                setattr(task, name, value)
            task.save()

    def _assert_sent_again_unwritten(self):
        self.pushed.assert_called_once()
        message, event = self.pushed.call_args.args
        self.assertEqual((message.id, event), (self.card.id, realtime_push.UPDATED))
        card = self._card()
        self.assertEqual(card.body, self.card.body)
        self.assertEqual(card.edited_at, self.card.edited_at)

    def test_a_new_description_leaves_the_card_alone(self):
        self._tool(UPDATE_TASK, content_text="A new description")

        self.pushed.assert_not_called()
        self.assertEqual(self._card().body, self.card.body)

    def test_what_only_the_list_shows_sends_the_card_again_unwritten(self):
        """MIP-3250: an open list reads its rows again when it hears the task's card."""
        parent = self._create(title="Parent")
        customer = ProjectCustomField.objects.create(
            team=self.team, project=self.project, field_name="Customer", field_type="text"
        )
        for fields in (
            {"start_date": "2026-12-01"},
            {"tags": [{"tagName": "Genos"}]},
            {"custom_field_values": {str(customer.field_id): "Acme"}},
            {"links": [{"url": "https://example.com", "title": "Spec"}]},
            {"parent_task_id": parent.task_id},
        ):
            with self.subTest(fields=list(fields)):
                self.pushed.reset_mock()
                self._save(**fields)
                self._assert_sent_again_unwritten()

    def test_a_queryset_update_of_a_list_field_sends_one_card_per_project(self):
        ids = [self.task.task_id, self._create(title="Second").task_id]
        self.pushed.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            update_tasks_recorded(
                TaskMaster.objects.filter(task_id__in=ids), cascade="test", start_date="2026-12-01"
            )

        self.pushed.assert_called_once()
        self.assertIn(self.pushed.call_args.args[0].task_id, ids)

    def test_a_write_over_many_tasks_sends_one_card(self):
        ids = [self.task.task_id, self._create(title="Second").task_id]
        self.pushed.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            for task in TaskMaster.objects.filter(task_id__in=ids):
                task.tags = [{"tagName": "Renamed"}]
                task._quiet_row_change = True
                task.save(update_fields=["tags", "ts_updated_at"])
            task_card_post.schedule_list_refresh(self.project.project_id, ids)

        self.pushed.assert_called_once()
        self.assertIn(self.pushed.call_args.args[0].task_id, ids)

    def test_a_start_date_over_mcp_sends_the_card_again(self):
        self._tool(UPDATE_TASK, start_date="2026-12-01")

        self._assert_sent_again_unwritten()

    def test_a_save_that_changes_nothing_writes_nothing(self):
        self._tool(UPDATE_TASK, status="WIP")
        self.pushed.reset_mock()

        # Saved again with a card field "changed" to what the card already shows.
        self.assertIsNone(task_card_post.refresh_task_card(self.task.task_id))

        self.pushed.assert_not_called()

    def test_a_task_with_no_card_gets_none_made(self):
        Message.objects.filter(pk=self.card.pk).delete()

        self._tool(UPDATE_TASK, title="Renamed")

        self.assertFalse(
            Message.objects.filter(task_id=self.task.task_id, parent_id__isnull=True).exists()
        )

    def test_a_failing_refresh_never_fails_the_edit(self):
        with mock.patch.object(task_card_post, "_refresh", side_effect=RuntimeError("boom")):
            self._tool(UPDATE_TASK, status="WIP")

        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).status, "WIP")

    def test_the_refresh_itself_never_raises(self):
        """`on_commit(robust=True)` would hide a raise from the test above; this is the function's
        own guard."""
        with mock.patch.object(task_card_post, "_refresh", side_effect=RuntimeError("boom")):
            self.assertIsNone(task_card_post.refresh_task_card(self.task.task_id))
            self.assertIsNone(task_card_post.refresh_milestone_card(0))

    def test_bulk_seeding_under_suppressed_activity_schedules_nothing(self):
        with suppress_task_activity():
            self._tool(UPDATE_TASK, status="WIP")

        self.pushed.assert_not_called()


class AppEditsRefreshTheCardTests(RefreshBase):
    def _put(self, **payload):
        self.authenticate()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.put(
                "/api/v2/task/", {"task_id": self.task.task_id, **payload}, format="json"
            )
        self.assertEqual(res.status_code, 200, res.data)

    def test_an_edit_made_in_the_app_is_refreshed_by_the_server(self):
        """No browser rewrite needed (MIP-2483): a screen that sends none, or a tab closed too
        soon, used to leave the card as it was."""
        self._put(status="WIP", priority="High")

        text = _text(self._card().body)
        self.assertIn("Status: WIP", text)
        self.assertIn("Priority: High", text)
        self.assertTrue(self.pushed.called)

    def test_a_cleared_due_date_leaves_the_card(self):
        self._put(due_date="2026-12-24")
        self.assertIn("Due: 📅 2026-12-24", _text(self._card().body))

        self._put(due_date=None)

        self.assertIn("Due: 📅 —", _text(self._card().body))

    def test_a_new_reporter_updates_the_card(self):
        self._put(reporter=str(self.user2.id))

        self.assertEqual(_mention_ids(self._card().body), [str(self.user2.id)] * 2)

    def test_a_bulk_cascade_that_writes_a_card_field_refreshes_it(self):
        """A queryset update fires no signal (an import's undo marks tasks Deleted this way)."""
        with self.captureOnCommitCallbacks(execute=True):
            update_tasks_recorded(
                TaskMaster.objects.filter(pk=self.task.pk), cascade="import_undo", status="Deleted"
            )

        self.assertIn("Status: Deleted", _text(self._card().body))

    def test_a_blocked_flip_the_server_derived_is_refreshed_even_inside_an_app_request(self):
        """Editing task A in the app flips task B to Blocked; the browser only rewrites A's card."""
        blocker = self._create(title="Blocker")
        set_current_user(self.user, via={"kind": "app"})
        try:
            with self.captureOnCommitCallbacks(execute=True):
                # Adding the edge is what flips the blocked task (the dependency signal).
                TaskDependency.objects.create(
                    blocker_task=blocker,
                    blocked_task=self.task,
                    team=self.team,
                    created_by=self.user,
                )
        finally:
            clear_current_user()

        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).status, "Blocked")
        self.assertIn("Status: Blocked", _text(self._card().body))

    def test_a_write_by_an_api_key_is_refreshed(self):
        set_current_user(self.user, via={"kind": "api_key", "key_id": "k"})
        try:
            self._tool(UPDATE_TASK, status="WIP")
        finally:
            clear_current_user()

        self.assertIn("Status: WIP", _text(self._card().body))


class ConversionCardTests(RefreshBase):
    def test_converting_to_a_milestone_and_back_rewrites_the_card(self):
        with self.captureOnCommitCallbacks(execute=True):
            milestone = convert_task_to_milestone(self.task.task_id)
        self.assertTrue(_text(self._card().body).startswith("🚩"))

        with self.captureOnCommitCallbacks(execute=True):
            convert_milestone_to_task(milestone.milestone_id)
        self.assertTrue(_text(self._card().body).startswith("🧾"))


class MilestoneCardRefreshTests(CardPostBase):
    def setUp(self):
        super().setUp()
        out = MANAGE_MILESTONE.run(
            {
                "action": "create",
                "project_id": self.project.project_id,
                "title": "Launch",
                "assignee_ids": [str(self.user2.id)],
            },
            self.ctx,
        )
        self.milestone = MilestoneMaster.objects.get(milestone_id=out["milestone_id"])
        self.card = Message.objects.get(
            channel=self.channel, task_id=self.milestone.task_id, parent_id__isnull=True
        )
        patcher = mock.patch.object(realtime_push, "push_message")
        self.pushed = patcher.start()
        self.addCleanup(patcher.stop)

    def _update(self, **args):
        with self.captureOnCommitCallbacks(execute=True):
            return MANAGE_MILESTONE.run(
                {
                    "action": "update",
                    "milestone_id": self.milestone.milestone_id,
                    **with_reason(args),
                    **args,
                },
                self.ctx,
            )

    def _card(self):
        return Message.objects.get(pk=self.card.pk)

    def test_a_new_status_and_due_date_update_the_milestone_card(self):
        self._update(status="WIP", due_date="2026-12-01")

        text = _text(self._card().body)
        self.assertIn("Status: WIP", text)
        self.assertIn("Due: 📅 2026-12-01", text)
        self.assertEqual(self._card().metadata["taskStatus"], "WIP")
        self.pushed.assert_called()

    def test_a_new_title_updates_the_milestone_card(self):
        self._update(title="Launch v2")

        self.assertTrue(_text(self._card().body).startswith("🚩 Launch v2"))

    def test_moving_the_milestone_to_another_sprint_updates_the_sprint_row(self):
        sprint = Sprint.objects.create(
            team=self.team,
            project=self.project,
            name="Sprint 7",
            sequence_number=7,
            start_date="2026-11-16",
            end_date="2026-11-29",
        )

        self._update(sprint_id=sprint.sprint_id)

        self.assertIn("Sprint: Sprint 7", _text(self._card().body))

    def test_changing_the_assignees_updates_the_assignees_row(self):
        self._update(assignee_ids=[str(self.user.id), str(self.user2.id)])

        # The reporter, then the assignees oldest-added first: user2 was there, user is new.
        self.assertEqual(
            _mention_ids(self._card().body),
            [str(self.user.id), str(self.user2.id), str(self.user.id)],
        )

    def test_deleting_the_milestone_says_so_on_its_card(self):
        with self.captureOnCommitCallbacks(execute=True):
            delete_milestone(self.milestone)

        self.assertIn("Status: Deleted", _text(self._card().body))
        self.assertEqual(self._card().metadata["taskStatus"], "Deleted")

    def test_renaming_and_deleting_the_sprint_updates_its_row(self):
        sprint = Sprint.objects.create(
            team=self.team,
            project=self.project,
            name="Sprint 7",
            sequence_number=7,
            start_date="2026-11-16",
            end_date="2026-11-29",
        )
        self._update(sprint_id=sprint.sprint_id)
        sprint.refresh_from_db()

        with self.captureOnCommitCallbacks(execute=True):
            update_sprint(sprint, name="Sprint seven")
        self.assertIn("Sprint: Sprint seven", _text(self._card().body))

        with self.captureOnCommitCallbacks(execute=True):
            delete_sprint(sprint)
        self.assertIn("Sprint: —", _text(self._card().body))

    def test_removing_every_assignee_reads_unassigned(self):
        self._update(assignee_ids=[])

        self.assertIn("Assignees: Unassigned", _text(self._card().body))


class DeletedPersonCardTests(RefreshBase):
    """A card names a person whose account row is gone (MIP-1725).

    `reporter` is SET_NULL, so a hard-deleted user (the demo teardown) leaves a task or milestone
    with no reporter. Building the card read `user.email` off `None`, the refresh raised, and
    `refresh_*_card` logged a WARNING with a traceback and left the card stale.
    """

    LOGGER = "origin.services.task_card_post"

    def _milestone(self):
        out = MANAGE_MILESTONE.run(
            {
                "action": "create",
                "project_id": self.project.project_id,
                "title": "Launch",
                "assignee_ids": [str(self.user2.id)],
            },
            self.ctx,
        )
        milestone = MilestoneMaster.objects.get(milestone_id=out["milestone_id"])
        # The reporter is the person who is about to go: user2, also its only assignee.
        MilestoneMaster.objects.filter(pk=milestone.pk).update(reporter=self.user2)
        return milestone

    def _milestone_card(self, milestone):
        return Message.objects.get(
            channel=self.channel, task_id=milestone.task_id, parent_id__isnull=True
        )

    def test_deleting_the_milestones_reporter_refreshes_its_card_quietly(self):
        """The measured path: the assignee row cascades away, its signal schedules the refresh,
        and by then the reporter is NULL."""
        milestone = self._milestone()

        with self.assertNoLogs(self.LOGGER, level="WARNING"):
            with self.captureOnCommitCallbacks(execute=True):
                self.user2.delete()

        self.assertIsNone(MilestoneMaster.objects.get(pk=milestone.pk).reporter_id)
        text = _text(self._milestone_card(milestone).body).split("\n")
        self.assertIn("Reporter: Deleted user", text)
        self.assertIn("Assignees: Unassigned", text)  # the refresh DID run: the assignee is gone

    def test_a_milestone_card_with_no_reporter_refreshes_on_any_later_edit(self):
        milestone = self._milestone()
        MilestoneMaster.objects.filter(pk=milestone.pk).update(reporter=None)

        with self.assertNoLogs(self.LOGGER, level="WARNING"):
            with self.captureOnCommitCallbacks(execute=True):
                MANAGE_MILESTONE.run(
                    {
                        "action": "update",
                        "milestone_id": milestone.milestone_id,
                        "status": "WIP",
                        "reason": "Test.",
                    },
                    self.ctx,
                )

        text = _text(self._milestone_card(milestone).body)
        self.assertIn("Status: WIP", text)
        self.assertIn("Reporter: Deleted user", text)

    def test_a_task_card_with_no_reporter_refreshes_quietly(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=None)

        with self.assertNoLogs(self.LOGGER, level="WARNING"):
            self._tool(UPDATE_TASK, status="WIP")

        text = _text(self._card().body)
        self.assertIn("Status: WIP", text)
        self.assertIn("Reporter: Deleted user", text)
        self.assertEqual(_mention_ids(self._card().body), [str(self.user2.id)])  # the assignee

    def test_a_task_with_neither_assignee_nor_reporter_still_refreshes(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=None, assignee=None)

        with self.assertNoLogs(self.LOGGER, level="WARNING"):
            self._tool(UPDATE_TASK, status="WIP")

        text = _text(self._card().body)
        self.assertIn("Assignee: Unassigned", text)
        self.assertIn("Reporter: Deleted user", text)

    def test_any_other_failure_is_still_logged_and_does_not_raise(self):
        """Only a missing person is tolerated: a broken row still shows as the warning."""
        milestone = self._milestone()
        with mock.patch.object(
            task_card_post.task_card, "card_mention", side_effect=AttributeError("email")
        ):
            with self.assertLogs(self.LOGGER, level="WARNING") as logs:
                self.assertIsNone(task_card_post.refresh_milestone_card(milestone.milestone_id))

        self.assertIn("milestone card refresh failed", logs.output[0])
