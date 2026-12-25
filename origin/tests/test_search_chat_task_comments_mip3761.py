"""Search inside a project chat finds the task comments its threads show (MIP-3761).

A task comment is indexed with its task, and shown in the project's chat by a copy of it. The index
is the stand-in of `test_search_one_chat_mip3747`, here with the chunks of the tasks too.
"""

import uuid
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.content_report_models import UserBlock
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine import message_search, quota
from origin.search_engine import search as engine
from origin.search_engine.chunkers.task_chunker import iter_task_chunks
from origin.services import unified_writer
from origin.services.task_card_move import move_task_cards
from origin.services.task_comment_manage import edit_comment, soft_delete_comment

from .block_support import said
from .test_quota_monthly import TEST_QUOTAS, _search_engine_with_quotas
from .test_search_one_chat_mip3747 import ChatSearchBase, Index


class WithTasks(Index):
    def __init__(self):
        super().__init__()
        self.docs += [c.to_dict() for entity in iter_task_chunks() for c in entity.chunks]


class EverythingWithTasks(WithTasks):
    applies_filters = False


class ProjectChatBase(ChatSearchBase):
    index_class = WithTasks

    def setUp(self):
        super().setUp()
        purge = mock.patch("origin.services.task_comment_manage.purge_task_comment")
        purge.start()
        self.addCleanup(purge.stop)
        self.project, self.pm = self.make_project("Rocket", [self.user, self.user2])
        self.task = self.make_task("Engine")

    def make_project(self, name, people):
        project = ProjectMaster.objects.create(team=self.team, project_name=name, owner=people[0])
        for person in people:
            ProjectMembers.objects.get_or_create(team=self.team, project=project, attendee=person)
        return project, Channel.objects.get(project=project, kind=ChannelKind.PM)

    def make_task(self, title, project=None, **more):
        return TaskMaster.objects.create(
            team=self.team, project=project or self.project, title=title, **more
        )

    def comment(self, text, *, task=None, sender=None, days_ago=0):
        """A comment and its copy in the project's chat, as `(comment, copy)`."""
        task = task or self.task
        number = TaskComments.objects.filter(task=task).count() + 1
        comment = TaskComments.objects.create(
            task=task, sender=sender or self.user, comment_id=number, comment_body=said(text)
        )
        copy = unified_writer.write_task_comment_as_thread_reply(
            task_id=task.task_id,
            comment_id=number,
            sender_id=str(comment.sender_id),
            body=comment.comment_body,
            bypass_flag=True,
        )
        self.assertIsNotNone(copy)
        sent = timezone.now() - timedelta(days=days_ago, seconds=1000 - copy.seq)
        TaskComments.objects.filter(pk=comment.pk).update(ts_sent_at=sent, ts_updated_at=sent)
        Message.all_rows.filter(pk=copy.pk).update(ts_sent_at=sent, ts_updated_at=sent)
        comment.refresh_from_db()
        copy.refresh_from_db()
        return comment, copy

    def in_chat(self, query, chat=None, **options):
        return self.ask(query, chat_id=str((chat or self.pm).id), per_message=True, **options)

    def rows(self, query, chat=None, **options):
        response = self.in_chat(query, chat, **options)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["results"]


class TaskCommentsInAProjectChatTests(ProjectChatBase):
    def test_a_comment_is_one_row_for_its_copy_in_the_thread(self):
        _, copy = self.comment("the turbopump leaks", sender=self.user2)
        (row,) = self.rows("turbopump")
        self.assertEqual(
            row,
            {
                "entity_type": "chat",
                "entity_id": f"pm:{self.pm.id}:thread:{copy.thread_root_id}",
                "title": "Rocket",
                "chat_type": "pm",
                "chat_id": str(self.pm.id),
                "thread_id": str(copy.thread_root_id),
                "message_id": str(copy.id),
                "is_thread_reply": True,
                "project_id": str(self.project.project_id),
                "snippet": "the turbopump leaks",
                "matched_terms": ["turbopump"],
                "sender_id": str(self.user2.id),
                "sender_name": "otheruser",
                "sent_at": copy.ts_sent_at.isoformat(),
                "updated_at": copy.ts_updated_at.isoformat(),
            },
        )

    def test_comments_and_messages_are_in_one_list_newest_first(self):
        _, first = self.comment("turbopump one")
        second = self.say("turbopump two", chat=self.pm)
        _, third = self.comment("turbopump three")
        fourth = self.say("turbopump four", chat=self.pm, root=third.thread_root)
        ids = [str(m.id) for m in (fourth, third, second, first)]
        self.assertEqual([r["message_id"] for r in self.rows("turbopump")], ids)

    def test_limit_and_pages_count_both(self):
        copies = [self.comment(f"turbopump {i}")[1] for i in range(5)]
        data = self.in_chat("turbopump", limit=3).json()
        self.assertEqual(len(data["results"]), 3)
        self.assertTrue(data["has_more"])
        with mock.patch.object(message_search, "POOL", 2):
            data = self.in_chat("turbopump").json()
        self.assertEqual(
            [r["message_id"] for r in data["results"]], [str(c.id) for c in reversed(copies)]
        )
        self.assertFalse(data["has_more"])

    def test_the_title_and_the_body_of_a_task_are_no_result(self):
        task = self.make_task("gimbal", content=said("gimbal details"))
        self.comment("something else", task=task)
        ids = {r["message_id"] for r in self.rows("gimbal")}
        # At most the card, which is a message of the chat.
        cards = Message.objects.filter(channel=self.pm, task=task, is_thread_reply=False)
        self.assertLessEqual(ids, {str(c.id) for c in cards})

    def test_another_projects_comments_are_not_in_this_chat(self):
        other, other_pm = self.make_project("Boat", [self.user])
        _, there = self.comment("turbopump", task=self.make_task("Sail", other))
        self.assertEqual(self.rows("turbopump"), [])
        self.assertEqual(
            [r["message_id"] for r in self.rows("turbopump", other_pm)], [str(there.id)]
        )

    def test_a_group_chat_asks_the_index_as_before(self):
        self.say("turbopump")
        self.comment("turbopump")
        index = WithTasks()
        self.assertEqual(len(self.rows("turbopump", self.chat, index=index)), 1)
        filters = index.bodies[0]["query"]["bool"]["filter"]
        self.assertIn({"terms": {"entity_type": ["chat"]}}, filters)
        self.assertIn({"term": {"chunk_type": "chat_message"}}, filters)
        self.assertIn({"term": {"chat_id": str(self.chat.id)}}, filters)

    def test_search_over_all_chats_is_unchanged(self):
        self.comment("turbopump")
        index = WithTasks()
        self.assertEqual(self.found("turbopump", index=index), [])
        self.assertNotIn("task_comment", str(index.bodies))

    def test_the_usual_search_shows_the_comment_once(self):
        self.comment("turbopump")
        data = self.ask("turbopump", use_vector=False).json()
        self.assertEqual([r["entity_type"] for r in data["results"]], ["task"])

    def test_the_query_sent_is_filtered_to_the_person_the_team_and_the_project(self):
        self.comment("turbopump")
        index = WithTasks()
        self.rows("turbopump", index=index)
        filters = index.bodies[0]["query"]["bool"]["filter"]
        self.assertIn({"term": {"team_id": str(self.team.team_id)}}, filters)
        acl = next(
            f["terms"]["acl_user_ids"] for f in filters if "acl_user_ids" in f.get("terms", {})
        )
        self.assertIn(str(self.user.id), acl)
        self.assertIn(
            "{'term': {'project_id': '%s'}}" % self.project.project_id,
            str(filters),
        )

    def test_it_asks_no_model(self):
        self.comment("turbopump")
        no_model = AssertionError("a model was asked")
        with (
            mock.patch("origin.search_engine.embeddings._get_embedder", side_effect=no_model),
            mock.patch.object(engine, "embed_one", side_effect=no_model),
        ):
            self.assertEqual(len(self.rows("turbopump")), 1)

    def test_queries_do_not_grow_with_the_comments(self):
        self.comment("turbopump 0")
        index = WithTasks()
        with CaptureQueriesContext(connection) as few:
            self.rows("turbopump", index=index)
        for i in range(1, 30):
            task = self.make_task(f"Part {i}") if i % 3 == 0 else self.task
            self.comment(f"turbopump {i}", task=task, sender=self.user2 if i % 2 else self.user)
        index = WithTasks()
        with CaptureQueriesContext(connection) as many:
            self.assertEqual(len(self.rows("turbopump", index=index, limit=100)), 30)
        self.assertLessEqual(len(many), len(few), [q["sql"] for q in many.captured_queries])


class OnlyCommentsThePersonMayReadTests(ProjectChatBase):
    """With `EverythingWithTasks` the index filters nothing and is not told of any change, so only
    the database check is tested. "Nothing" is the exact answer of a search that matches nothing."""

    index_class = EverythingWithTasks

    def assert_nothing(self, index, chat=None):
        response = self.in_chat("turbopump", chat, index=index)
        nothing = self.in_chat("turbopump", chat, index=mock.Mock(**{"search.return_value": {}}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), nothing.json())
        self.assertEqual(response.json()["results"], [])

    def test_a_comment_is_found(self):
        _, copy = self.comment("turbopump")
        self.assertEqual([r["message_id"] for r in self.rows("turbopump")], [str(copy.id)])

    def test_a_person_outside_the_project_gets_the_answer_of_no_such_chat(self):
        self.comment("turbopump secret")
        self.authenticate(self.stranger)
        outside = self.in_chat("turbopump")
        nothing = self.ask("turbopump", chat_id=str(uuid.uuid4()), per_message=True)
        self.assertEqual((outside.status_code, nothing.status_code), (404, 404))
        self.assertEqual(outside.json(), nothing.json())

    def test_a_person_who_left_the_project_gets_the_answer_of_no_such_chat(self):
        self.comment("turbopump")
        index = self.index_class()
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        self.authenticate(self.user2)
        self.assertEqual(self.in_chat("turbopump", index=index).status_code, 404)

    def test_a_deleted_comment(self):
        comment, _ = self.comment("turbopump")
        index = self.index_class()
        soft_delete_comment(comment)
        self.assert_nothing(index)

    def test_a_deleted_comment_whose_copy_is_left(self):
        comment, _ = self.comment("turbopump")
        index = self.index_class()
        TaskComments.objects.filter(pk=comment.pk).update(is_deleted=True)
        self.assert_nothing(index)

    def test_a_copy_deleted_in_the_chat(self):
        _, copy = self.comment("turbopump")
        index = self.index_class()
        Message.objects.filter(pk=copy.pk).update(deleted_at=timezone.now())
        self.assert_nothing(index)

    def test_a_comment_of_a_deleted_task(self):
        self.comment("turbopump")
        index = self.index_class()
        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)
        self.assert_nothing(index)

    def test_a_comment_of_a_deleted_project(self):
        self.comment("turbopump")
        index = self.index_class()
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assert_nothing(index)

    def test_a_copy_held_back(self):
        _, copy = self.comment("turbopump", sender=self.user2)
        index = self.index_class()
        Message.all_rows.filter(pk=copy.pk).update(withheld=True)
        self.assert_nothing(index)

    def test_a_task_moved_to_a_project_the_person_is_not_in(self):
        self.comment("turbopump")
        index = self.index_class()
        hidden, hidden_pm = self.make_project("Hidden", [self.stranger])
        TaskMaster.objects.filter(pk=self.task.pk).update(project=hidden)
        # Its card is still here: the person may not read the task any more.
        self.assert_nothing(index)
        move_task_cards([self.task.pk], project_id=hidden.project_id)
        self.assertTrue(Message.objects.filter(channel=hidden_pm, task=self.task).exists())
        self.assert_nothing(index)

    def test_a_task_moved_to_another_project_of_the_person(self):
        _, copy = self.comment("turbopump")
        index = self.index_class()
        other, other_pm = self.make_project("Boat", [self.user])
        TaskMaster.objects.filter(pk=self.task.pk).update(project=other)
        move_task_cards([self.task.pk], project_id=other.project_id)
        self.assert_nothing(index)
        found = self.rows("turbopump", other_pm, index=index)
        self.assertEqual([r["message_id"] for r in found], [str(copy.id)])
        self.assertEqual(found[0]["chat_id"], str(other_pm.id))

    def test_a_comment_without_a_copy(self):
        TaskComments.objects.create(
            task=self.task, sender=self.user, comment_id=1, comment_body=said("turbopump")
        )
        self.assert_nothing(self.index_class())

    def test_an_edited_comment_is_answered_with_its_words_of_now(self):
        comment, copy = self.comment("turbopump")
        index = self.index_class()
        edit_comment(comment, said("removed on purpose"))
        copy.refresh_from_db()
        self.assertIn("purpose", str(copy.body))
        self.assert_nothing(index)

    def test_comments_before_the_history_window(self):
        quota.invalidate_effective_tier([self.user.id])
        self.addCleanup(quota.invalidate_effective_tier, [self.user.id])
        with override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS)):
            self.comment("turbopump", days_ago=120)
            self.assert_nothing(self.index_class())
            self.assert_nothing(WithTasks())
            _, new = self.comment("turbopump")
            for index in (self.index_class(), WithTasks()):
                rows = self.rows("turbopump", index=index)
                self.assertEqual([r["message_id"] for r in rows], [str(new.id)])

    def test_has_more_does_not_count_comments_before_the_history_window(self):
        quota.invalidate_effective_tier([self.user.id])
        self.addCleanup(quota.invalidate_effective_tier, [self.user.id])
        with (
            override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS)),
            mock.patch.object(message_search, "POOL", 1),
            mock.patch.object(message_search, "MAX_PAGES", 1),
        ):
            self.comment("turbopump", days_ago=120)
            self.assert_nothing(WithTasks())

    def test_what_is_left_out_is_not_in_has_more(self):
        _, shown = self.comment("turbopump shown")
        gone, _ = self.comment("turbopump gone")
        index = self.index_class()
        TaskComments.objects.filter(pk=gone.pk).update(is_deleted=True)
        data = self.in_chat("turbopump", index=index, limit=1).json()
        self.assertEqual([r["message_id"] for r in data["results"]], [str(shown.id)])
        self.assertFalse(data["has_more"])

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_a_blocked_persons_comment_is_marked(self):
        self.comment("turbopump", sender=self.user2)
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        (row,) = self.rows("turbopump")
        self.assertIs(row["fromBlocked"], True)
