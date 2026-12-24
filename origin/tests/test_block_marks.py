"""What a blocked person says in a shared place carries `fromBlocked` for the person who blocked
them, when a page loads and in search, and for nobody else (MIP-3628)."""

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import Activity, ActivityType, Message, MessagePin
from origin.models.common.content_report_models import UserBlock
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine import blocked_hits
from origin.search_engine import search as search_module
from origin.search_engine.chunkers.base import make_snippet
from origin.search_engine.chunkers.chat_chunker import _search_text_with_context
from origin.services import realtime_push
from origin.tests.block_support import BlockTestCase, said, shape

MARK = "fromBlocked"


def marked(value) -> int:
    """How many rows of an answer carry the mark."""
    return json.dumps(value).count(f'"{MARK}": true')


class ChatMarkTests(BlockTestCase):
    def setUp(self):
        super().setUp()
        self.room = self.group()
        self.url = f"/api/v3/channels/{self.room.id}"
        self.root = self.say(self.bob, "from bob")
        self.say(self.cleo, "from cleo")
        self.say(self.bob, "reply", parent_id=self.root)
        self.last = self.say(self.bob, "last from bob")
        MessagePin.objects.create(message_id=self.root, channel=self.room, pinned_by=self.cleo)

    def say(self, user, text, **body):
        response = self.client_of(user).post(
            f"{self.url}/messages/", {"body": said(text), "body_text": text, **body}, format="json"
        )
        self.assertNotIn(MARK, response.content.decode())
        return response.json()["id"]

    def reads(self, user):
        client = self.client_of(user)
        return {
            "messages": client.get(f"{self.url}/messages/"),
            "threads": client.get(f"{self.url}/threads/"),
            "older": client.get(f"{self.url}/messages/older/", {"before": self.last}),
            "one": client.get(f"/api/v3/messages/{self.root}/"),
            "pins": client.get(f"{self.url}/message_pins/"),
            "chat": client.get(f"{self.url}/"),
            "chats": client.get("/api/v3/channels/", {"team_id": self.team.team_id}),
        }

    def marks(self, user):
        return {name: marked(r.json()) for name, r in self.reads(user).items()}

    def test_only_the_person_who_blocked_sees_marks(self):
        before = {
            u.username: {k: shape(r.json()) for k, r in self.reads(u).items()} for u in self.people
        }
        self.block()
        self.assertEqual(
            self.marks(self.anna),
            {"messages": 2, "threads": 1, "older": 1, "one": 1, "pins": 1, "chat": 0, "chats": 1},
        )
        for user in (self.bob, self.cleo):
            now = {k: shape(r.json()) for k, r in self.reads(user).items()}
            self.assertEqual(now, before[user.username])
        self.unblock()
        self.assertFalse(any(self.marks(self.anna).values()))

    @property
    def people(self):
        return (self.anna, self.bob, self.cleo)

    def test_the_words_come_with_the_mark(self):
        self.block()
        rows = self.client_of(self.anna).get(f"{self.url}/messages/").json()["data"]["messages"]
        self.assertEqual({r["bodyText"]: r.get(MARK) for r in rows}["last from bob"], True)
        self.assertNotIn(MARK, next(r for r in rows if r["bodyText"] == "from cleo"))

    def test_a_deleted_message_has_no_mark(self):
        self.block()
        self.client_of(self.bob).delete(f"/api/v3/messages/{self.last}/")
        rows = self.client_of(self.anna).get(
            f"{self.url}/messages/", {"since": (timezone.now() - timedelta(days=1)).isoformat()}
        )
        gone = next(r for r in rows.json()["data"]["messages"] if r["id"] == self.last)
        self.assertNotIn(MARK, gone)

    def test_what_goes_to_a_room_has_no_mark(self):
        self.block()
        # genos-sockets hands this answer on to the people who are added to the chat.
        for sockets in (True, False):
            chat = self.client_of(self.anna, sockets=sockets).get(f"{self.url}/")
            self.assertEqual(chat.json()["channel"]["latestMessage"]["id"], self.last)
            self.assertNotIn(MARK, chat.content.decode())
        for sockets in (True, False):
            for user in (self.anna, self.bob):
                client = self.client_of(user, sockets=sockets)
                sent = client.post(f"{self.url}/messages/", {"body": said("x")}, format="json")
                edited = client.patch(
                    f"/api/v3/messages/{sent.json()['id']}/", {"body": said("y")}, format="json"
                )
                self.assertNotIn(MARK, (sent.content + edited.content).decode())
        with (
            patch.object(realtime_push.after_save, "submit") as submit,
            self.captureOnCommitCallbacks(execute=True),
        ):
            realtime_push.push_messages([uuid.UUID(self.root)], realtime_push.UPDATED)
        self.assertNotIn(MARK, str(submit.call_args.args[3]))

    def test_one_query_for_a_whole_answer(self):
        def count(name):
            with CaptureQueriesContext(connection) as seen:
                self.client_of(self.anna).get(*calls[name])
            return len(seen)

        calls = {
            "messages": (f"{self.url}/messages/",),
            "threads": (f"{self.url}/threads/",),
            "pins": (f"{self.url}/message_pins/",),
        }
        self.block()
        for name in calls:
            count(name)
            on = count(name)
            with override_settings(REPORT_AND_BLOCK_ENABLED=False):
                self.assertEqual(on, count(name) + 1, name)
        for _ in range(4):
            self.say(self.bob, "more")
        before = count("messages")
        self.say(self.bob, "more")
        self.assertEqual(count("messages"), before)


class CommentAndSearchMarkTests(BlockTestCase):
    def setUp(self):
        super().setUp()
        project = ProjectMaster.objects.create(team=self.team, project_name="P", owner=self.owner)
        for user in (self.anna, self.bob, self.cleo):
            ProjectMembers.objects.get_or_create(project=project, team=self.team, attendee=user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=project, title="T", reporter=self.anna
        )
        for number, user in enumerate((self.bob, self.cleo, self.bob), start=1):
            TaskComments.objects.create(
                task=self.task, sender=user, comment_id=number, comment_body=said("c")
            )

    def comments(self, user):
        return self.client_of(user).get(
            "/api/v2/task/comment/", {"task_id": self.task.task_id, "user_id": str(user.id)}
        )

    def test_task_comments(self):
        others = [self.comments(u).content for u in (self.bob, self.cleo)]
        self.block()
        rows = self.comments(self.anna).json()
        self.assertEqual([r.get(MARK) for r in rows], [True, None, True])
        self.assertEqual([self.comments(u).content for u in (self.bob, self.cleo)], others)

    def hits(self):
        def hit(chunk_id, entity, kind, **source):
            source = {
                "chunk_id": chunk_id,
                "entity_type": entity.split(":")[0],
                "entity_id": entity,
                "chunk_type": kind,
                "snippet_text": "words",
                "title": "t",
                **source,
            }
            return {"_id": chunk_id, "_source": source}

        task = f"task:{self.task.task_id}"
        chat = "gm:6f1b2c3e-0000-4000-8000-00000000000a"
        message = "6f1b2c3e-0000-4000-8000-00000000000b"
        return [
            hit(f"chat:{chat}:msg:{message}", chat, "chat_message", author_id=str(self.bob.id)),
            hit(f"chat:{chat}2:msg:{message}", "gm:2", "chat_message", author_id=str(self.cleo.id)),
            hit(f"{task}:comment:1", task, "task_comment"),
            hit("task:0:comment:2", "task:0", "task_comment"),
            hit("task:0:title", "task:9", "task_title", task_assignee_id=str(self.bob.id)),
        ]

    def search(self, user, **kwargs):
        with (
            patch.object(search_module, "_run_keyword", return_value=self.hits()),
            patch.object(search_module, "get_client"),
            patch.object(search_module, "_pin_display_id_matches", lambda rows, *a, **k: rows),
        ):
            return search_module.search(
                query="words",
                team_id=str(self.team.team_id),
                user_id=str(user.id),
                use_vector=False,
                min_score_ratio=0,
                min_score=0,
                **kwargs,
            )["results"]

    def test_search(self):
        before = self.search(self.cleo)
        self.block()
        rows = {r["entity_id"]: r for r in self.search(self.anna)}
        self.assertEqual(
            {entity for entity, row in rows.items() if row.get(MARK)},
            {"gm:6f1b2c3e-0000-4000-8000-00000000000a", f"task:{self.task.task_id}"},
        )
        self.assertEqual(len(rows), 5)
        self.assertEqual(self.search(self.cleo), before)
        self.assertNotIn("_written_by", str(rows) + str(before))

    def test_the_assistants_search_is_unchanged(self):
        before = self.search(self.anna, for_agent=True, mode="typeahead")
        self.block()
        self.assertEqual(self.search(self.anna, for_agent=True, mode="typeahead"), before)

    def rows_of(self, chunk_type, text, words, *, thread=None, author=None):
        """The result rows when `words` were found in a chunk of this text."""
        marked_text = text.replace(words, f"\x02{words}\x03")
        own = text.rsplit("\n\nMessage:\n", 1)[-1]
        hit = {
            "_id": "chat:gm:c:msg:6f1b2c3e-0000-4000-8000-00000000000b",
            "_source": {
                "entity_type": "chat",
                "entity_id": "gm:c",
                "chunk_type": chunk_type,
                "snippet_text": make_snippet(own),
                "title": "t",
                "thread_id": str(thread) if thread else None,
                "author_id": str(author.id) if author else None,
            },
            "highlight": {"search_text": [marked_text]},
        }
        with patch.object(self, "hits", return_value=[hit]):
            return {u.username: self.search(u)[0] for u in (self.anna, self.cleo)}

    def test_words_found_in_the_message_before(self):
        long = "start " * 60 + "invoice " + "end " * 60
        for before, after, is_marked in ((self.bob, self.cleo, False), (self.cleo, self.bob, True)):
            text = _search_text_with_context("ok thanks", [long])
            UserBlock.objects.all().delete()
            plain = self.rows_of("chat_message", text, "invoice", author=after)["anna"]
            self.assertIn("invoice", plain["snippet"])
            self.block()
            rows = self.rows_of("chat_message", text, "invoice", author=after)
            self.assertEqual(rows["cleo"], plain)
            self.assertEqual(rows["anna"].get(MARK, False), is_marked, before.username)
            self.assertEqual(rows["anna"]["snippet"], "ok thanks")

    def test_words_found_in_the_message_itself(self):
        long = "start " * 60 + "invoice " + "end " * 60
        text = _search_text_with_context(long, ["earlier"])
        self.block()
        row = self.rows_of("chat_message", text, "invoice", author=self.bob)["anna"]
        self.assertIn("invoice", row["snippet"])
        self.assertIs(row[MARK], True)

    def test_a_thread_as_one_text(self):
        room = self.group()
        said_by = [(self.cleo, "root " * 70), (self.bob, "bobs " * 90), (self.cleo, "tail " * 90)]
        root = None
        for seq, (user, text) in enumerate(said_by, start=1):
            message = Message.objects.create(
                channel=room, sender=user, seq=seq, body=said(text), thread_root=root, parent=root
            )
            root = root or message
        text = "\n".join(t.strip() for _, t in said_by)
        self.block()
        for words, is_marked in (("root", False), ("bobs", True), ("tail tail tail end", False)):
            chunk = text + " tail tail tail end" if "end" in words else text
            rows = self.rows_of("chat_thread_window", chunk, words, thread=root.pk)
            self.assertEqual(rows["anna"].get(MARK, False), is_marked, words)
            self.assertNotIn(MARK, rows["cleo"])

    def test_a_passage_that_shows_part_of_a_message(self):
        for shown, text, want in (
            ("… of bob and then", "all of bob", True),
            ("so says bob …", "bob says", True),
            ("a b c", "b", True),
            ("abc", "b", False),
            ("… only this …", "not only this here", True),
            ("あいう えお", "かあいう", True),
            ("", "b", False),
            (None, "b", False),
        ):
            self.assertEqual(blocked_hits._shows(shown, text), want, shown)

    def test_no_query_without_the_switch_and_at_most_three_with_it(self):
        rows = [
            {"_written_by": {"author": str(self.bob.id)}},
            {"_written_by": {"comment": (self.task.task_id, 1)}},
            {"_written_by": {"thread": uuid.uuid4()}},
            {},
        ]
        with override_settings(REPORT_AND_BLOCK_ENABLED=False), self.assertNumQueries(0):
            blocked_hits.mark_hits([dict(r) for r in rows], str(self.anna.id))
        with self.assertNumQueries(1):
            blocked_hits.mark_hits([dict(r) for r in rows], str(self.anna.id))
        self.block()
        with self.assertNumQueries(3):
            blocked_hits.mark_hits(rows, str(self.anna.id))
        self.assertEqual(rows, [{MARK: True}, {MARK: True}, {}, {}])


class OtherDevicesTests(BlockTestCase):
    def test_the_list_is_read_again_on_the_persons_own_devices(self):
        from origin.services import user_blocks

        sent = []
        with patch.object(realtime_push.after_save, "submit", lambda *a: sent.append(a)):
            for change in (
                lambda: user_blocks.block(self.anna, self.bob.id),
                lambda: user_blocks.block(self.anna, self.bob.id),
                lambda: user_blocks.unblock(self.anna, self.bob.id),
                lambda: user_blocks.unblock(self.anna, self.bob.id),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    change()
        self.assertEqual([a[3] for a in sent], [{"userId": str(self.anna.id)}] * 2)
        self.assertEqual({a[4] for a in sent}, {"/internal/broadcast/blocks"})
        self.assertFalse(UserBlock.objects.exists())


class FeedTests(BlockTestCase):
    def test_a_feed_row_has_no_mark(self):
        room = self.group()
        self.client_of(self.anna).post(
            f"/api/v3/channels/{room.id}/messages/", {"body": said("x")}, format="json"
        )
        self.block()
        feed = self.client_of(self.cleo).get("/api/v3/activities/", {"team_id": self.team.team_id})
        self.assertNotIn(MARK, feed.content.decode())
        self.assertTrue(Activity.objects.exclude(activity_type=ActivityType.REACTION).exists())
