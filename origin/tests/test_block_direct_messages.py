"""What B writes to A while A blocks B stays with B (MIP-3628): B sees an ordinary message
everywhere, A never sees anything, also not after unblocking."""

import json
import re
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from origin.models.chat.unified_models import (
    Activity,
    Channel,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.search_engine.agent import thread_summary
from origin.search_engine.agent.source_visibility import removed_since
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.fetch_chat_thread import FETCH_CHAT_THREAD
from origin.search_engine.agent.tools.list_my_chats import LIST_MY_CHATS
from origin.search_engine.agent.tools.list_my_mentions import LIST_MY_MENTIONS
from origin.search_engine.chunkers import chat_chunker
from origin.search_engine.chunkers.base import own_chunk_id, shown_chunk_id
from origin.search_engine.models import RagChunk, SearchAclDirty, ThreadSummary
from origin.services import realtime_push, tombstone_prune, undelivered
from origin.services.account_deletion import delete_account
from origin.services.account_export import build_export
from origin.services.unread_badge import unread_badge_total
from origin.tests.block_support import BlockTestCase, said, shape
from origin.tests.test_block_notifications import mention
from origin.views.common.media_views import _may_read_media

SECRET = "the-secret-words"


class DirectMessageCase(BlockTestCase):
    def setUp(self):
        super().setUp()
        self.dm = self.chat(ChannelKind.DM, self.anna, self.bob, title="")
        lo, hi = sorted((self.anna.id, self.bob.id), key=str)
        ChannelDirectPair.objects.create(channel=self.dm, user_lo=lo, user_hi=hi)
        self.as_bob = self.client_of(self.bob)
        self.as_anna = self.client_of(self.anna)
        self.url = f"/api/v3/channels/{self.dm.id}/messages/"

    def send(self, text=SECRET, client=None, **body):
        response = (client or self.as_bob).post(
            self.url, {"body": said(text), "body_text": text, **body}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()

    def edit(self, message_id, text):
        response = self.as_bob.patch(
            f"/api/v3/messages/{message_id}/",
            {"body": said(text), "body_text": text},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def everything(self, client, message_ids=(), root=None):
        """Every read of the chat API, as one text."""
        old = (timezone.now() - timedelta(days=1)).isoformat()
        team = {"team_id": self.team.team_id}
        chat = f"/api/v3/channels/{self.dm.id}"
        reads = [
            (self.url, {}),
            (self.url, {"since": old}),
            (f"{chat}/threads/", {}),
            (f"{chat}/threads/", {"since": old}),
            (f"{chat}/", {}),
            (f"{chat}/message_pins/", {}),
            ("/api/v3/channels/", team),
            ("/api/v3/activities/", team),
            ("/api/v3/flags/", {}),
            *((f"/api/v3/messages/{pk}/", {}) for pk in message_ids),
            *((f"{chat}/messages/older/", {"before": pk}) for pk in message_ids),
        ]
        if root:
            reads.append((f"{chat}/messages/older/", {"thread_root_id": root}))
        return "\n".join(
            f"{url} {r.status_code} {r.content.decode()}"
            for url, query in reads
            for r in [client.get(url, query)]
        )


class SentWhileBlockedTests(DirectMessageCase):
    def test_the_sender_is_answered_the_same(self):
        first = self.send("before")["id"]
        for body in ({}, {"body": mention(self.anna)}, {"parent_id": first}):
            with self.subTest(body=body):
                key = str(uuid.uuid4())

                def call(body=body, key=key):
                    return self.as_bob.post(
                        self.url,
                        {
                            "body": said("x"),
                            "body_text": "x",
                            "correlation_id": f"{key}{len(Message.all_rows.all())}",
                            **body,
                        },
                        format="json",
                    )

                self.assert_same_answer(call)
                self.unblock()

    def test_the_other_person_never_gets_it(self):
        kept = self.send("hello")["id"]
        self.block()
        lost = self.send()["id"]
        for moment in ("blocked", "unblocked"):
            with self.subTest(moment):
                text = self.everything(self.as_anna, [kept, lost])
                self.assertNotIn(SECRET, text)
                self.assertIn(f"/messages/{lost}/ 404", text)
                self.assertNotIn(lost, text.replace(f"/messages/{lost}/ 404", ""))
                self.assertEqual(unread_badge_total(self.anna.id), 0 if moment == "blocked" else 1)
            self.unblock()
        self.assertEqual(Activity.objects.filter(recipient=self.anna).count(), 1)

    def test_the_sender_reads_it_like_any_message(self):
        def reads():
            Message.all_rows.all().delete()
            first = self.send("one")["id"]
            second = self.send("two")["id"]
            reply = self.send("three", parent_id=first)["id"]
            return self.everything(self.as_bob, [first, second, reply], root=first)

        before = reads()
        self.block()
        during = reads()
        self.assertIn("three", during)
        numbers = r'"(?:seq|lastReadSeq)":\d+'
        import re

        self.assertEqual(re.sub(numbers, "", shape(before)), re.sub(numbers, "", shape(during)))

    def test_what_comes_after_unblocking_arrives(self):
        self.block()
        self.send()
        self.unblock()
        self.send("back again")
        text = self.everything(self.as_anna)
        self.assertIn("back again", text)
        self.assertNotIn(SECRET, text)

    def test_the_person_who_blocked_can_still_write(self):
        self.block()
        self.send("from anna", client=self.as_anna)
        self.assertIn("from anna", self.everything(self.as_bob))

    def test_only_the_block_of_the_other_person_counts(self):
        self.block(blocker=self.cleo)
        self.block(blocker=self.bob, blocked=self.anna)
        self.assertFalse(Message.all_rows.get(pk=self.send()["id"]).withheld)

    def test_a_group_is_a_shared_place(self):
        self.block()
        for kind in (ChannelKind.GM, ChannelKind.MDM):
            room = self.chat(kind, self.anna, self.bob, self.cleo)
            response = self.as_bob.post(
                f"/api/v3/channels/{room.id}/messages/", {"body": said("x")}, format="json"
            )
            self.assertFalse(Message.all_rows.get(pk=response.json()["id"]).withheld)

    def test_a_resend_gives_the_same_row(self):
        self.block()
        one, two = (self.send(correlation_id="c1") for _ in range(2))
        self.assertEqual(one["id"], two["id"])

    @override_settings(REPORT_AND_BLOCK_ENABLED=False)
    def test_with_the_switch_off_a_message_arrives(self):
        self.block()
        self.send()
        self.assertIn(SECRET, self.everything(self.as_anna))

    def test_turning_the_switch_off_later_delivers_nothing(self):
        self.block()
        self.send()
        with override_settings(REPORT_AND_BLOCK_ENABLED=False):
            self.assertNotIn(SECRET, self.everything(self.as_anna))
            self.assertIn(SECRET, self.everything(self.as_bob))


class ThreadTests(DirectMessageCase):
    def test_a_reply_is_counted_for_its_sender_only(self):
        root = self.send("root", client=self.as_anna)["id"]
        self.send("seen", parent_id=root)
        self.block()
        lost = self.send(parent_id=root)["id"]

        def count(client):
            return client.get(f"/api/v3/messages/{root}/").json()["replyCount"]

        self.assertEqual((count(self.as_anna), count(self.as_bob)), (1, 2))
        self.unblock()
        self.send("later", parent_id=root)
        self.assertEqual((count(self.as_anna), count(self.as_bob)), (2, 3))
        self.assertEqual(self.as_bob.delete(f"/api/v3/messages/{lost}/").status_code, 204)
        self.assertEqual((count(self.as_anna), count(self.as_bob)), (2, 2))

    def test_a_reply_under_a_message_that_never_arrived(self):
        self.block()
        root = self.send()["id"]
        self.unblock()
        reply = self.send("under it", parent_id=root)
        self.assertTrue(Message.all_rows.get(pk=reply["id"]).withheld)
        self.assertNotIn("under it", self.everything(self.as_anna))
        self.assertEqual(self.as_bob.get(f"/api/v3/messages/{root}/").json()["replyCount"], 1)
        self.assertEqual(Activity.objects.filter(recipient=self.anna).count(), 0)

    def test_the_other_person_cannot_answer_mark_or_pin_it(self):
        self.block()
        lost = self.send()["id"]
        self.unblock()
        gone = str(uuid.uuid4())
        for call in (
            lambda pk: self.as_anna.post(self.url, {"body": [], "parent_id": pk}, format="json"),
            lambda pk: self.as_anna.post(
                f"/api/v3/messages/{pk}/reactions/", {"emoji": "👍"}, format="json"
            ),
            lambda pk: self.as_anna.post(f"/api/v3/messages/{pk}/flag/"),
            lambda pk: self.as_anna.post(f"/api/v3/messages/{pk}/message_pin/"),
            lambda pk: self.as_anna.delete(f"/api/v3/messages/{pk}/"),
            lambda pk: self.as_anna.patch(f"/api/v3/messages/{pk}/", {"body": []}, format="json"),
            lambda pk: self.as_anna.put(
                f"/api/v3/channels/{self.dm.id}/read_cursor/",
                {"last_read_message_id": pk},
                format="json",
            ),
        ):
            answer, missing = call(lost), call(gone)
            self.assertEqual(answer.status_code, 404)
            self.assertEqual(answer.content, missing.content)


class EditTests(DirectMessageCase):
    def test_an_edit_during_a_block_is_the_senders_alone(self):
        message = self.send("first words")["id"]

        def call():
            return self.as_bob.patch(
                f"/api/v3/messages/{message}/",
                {"body": said(SECRET), "body_text": SECRET},
                format="json",
            )

        self.assert_same_answer(call)
        # The comparison wrote the words once before the block: start from known ones.
        self.unblock()
        self.edit(message, "first words")
        self.block()
        self.edit(message, "changed words")
        for _ in range(2):
            anna, bob = self.everything(self.as_anna, [message]), self.everything(self.as_bob)
            self.assertIn("first words", anna)
            self.assertNotIn("changed words", anna)
            self.assertIn("changed words", bob)
            self.assertNotIn("first words", bob)
            self.unblock()
        self.edit(message, "for both")
        self.assertIn("for both", self.everything(self.as_anna))
        self.assertIsNone(Message.objects.get(pk=message).undelivered)

    def test_mentions_follow_the_senders_words(self):
        message = self.send("plain")["id"]
        self.block()
        response = self.as_bob.patch(
            f"/api/v3/messages/{message}/", {"body": mention(self.anna)}, format="json"
        ).json()
        self.assertEqual([m["mentionedUserId"] for m in response["mentions"]], [str(self.anna.id)])
        again = self.as_bob.get(f"/api/v3/messages/{message}/").json()
        self.assertEqual(again["mentions"], response["mentions"])
        self.assertEqual(self.as_anna.get(f"/api/v3/messages/{message}/").json()["mentions"], [])

    def test_a_delete_is_for_both(self):
        message = self.send("words")["id"]
        self.block()
        self.edit(message, SECRET)
        self.as_bob.delete(f"/api/v3/messages/{message}/")
        row = Message.all_rows.get(pk=message)
        self.assertEqual((row.body, row.body_text, row.undelivered), ([], "", None))
        listed = self.as_anna.get(
            self.url, {"since": (timezone.now() - timedelta(days=1)).isoformat()}
        ).json()
        self.assertIsNotNone(listed["data"]["messages"][0]["deletedAt"])


class FileTests(DirectMessageCase):
    def upload(self, message_id):
        response = self.as_bob.post(
            f"/api/v3/messages/{message_id}/attachments/",
            {"file": SimpleUploadedFile("plan.txt", b"text")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content[:200])
        return MessageAttachment.all_rows.get(pk=response.json()["id"])

    def test_files(self):
        early = self.send("early")["id"]
        shared = self.upload(early)
        self.block()
        lost = self.upload(self.send()["id"])
        added = self.upload(early)
        self.unblock()
        for file, readable in ((shared, True), (lost, False), (added, False)):
            self.assertTrue(_may_read_media(file.file.name, self.bob.id))
            self.assertEqual(_may_read_media(file.file.name, self.anna.id), readable)
        names = lambda client: [  # noqa: E731
            a["id"] for a in client.get(f"/api/v3/messages/{early}/").json()["attachments"]
        ]
        self.assertEqual(names(self.as_anna), [str(shared.id)])
        self.assertCountEqual(names(self.as_bob), [str(shared.id), str(added.id)])

    def test_a_later_edit_does_not_tell_the_room_about_them(self):
        root = self.send("early", correlation_id="c1")["id"]
        shared = str(self.upload(root).id)
        self.block()
        added = str(self.upload(root).id)
        self.send(parent_id=root)
        self.unblock()
        url = f"/api/v3/messages/{root}/"
        sockets = self.client_of(self.bob, sockets=True)
        words = {"body": said("w"), "body_text": "w"}
        again = {"body": said("early"), "body_text": "early", "correlation_id": "c1"}
        for answer in (
            sockets.patch(url, words, format="json").json(),
            sockets.post(self.url, again, format="json").json(),
        ):
            self.assertNotIn("_only_to", answer)
            self.assertEqual(answer["replyCount"], 1)
            self.assertCountEqual([a["id"] for a in answer["attachments"]], [shared, added])
            everyone, bob = answer["_copies"]["all"], answer["_copies"][str(self.bob.id)]
            self.assertEqual(everyone["replyCount"], 0)
            self.assertEqual([a["id"] for a in everyone["attachments"]], [shared])
            self.assertEqual(bob["replyCount"], 1)
            self.assertCountEqual([a["id"] for a in bob["attachments"]], [shared, added])
        self.assertNotIn("_copies", self.as_bob.patch(url, words, format="json").json())

        with (
            patch.object(realtime_push.after_save, "submit") as submit,
            self.captureOnCommitCallbacks(execute=True),
        ):
            realtime_push.push_message(Message.objects.get(pk=root), realtime_push.UPDATED)
        (room, room_path), (own, own_path) = [c.args[3:5] for c in submit.call_args_list]
        self.assertEqual(
            (room_path, own_path), (realtime_push.MESSAGE_PATH, realtime_push.OWN_MESSAGE_PATH)
        )
        self.assertNotIn(added, json.dumps(room))
        self.assertEqual(room["message"]["replyCount"], 0)
        self.assertEqual(own["userId"], str(self.bob.id))
        self.assertIn(added, json.dumps(own))
        self.assertEqual(own["message"]["replyCount"], 1)


class StartingAChatTests(DirectMessageCase):
    def start(self, client, other):
        return client.post(
            "/api/v3/channels/",
            {
                "team_id": self.team.team_id,
                "kind": ChannelKind.DM,
                "other_user_id": str(other.id),
            },
            format="json",
        )

    def listed(self, client):
        rows = client.get("/api/v3/channels/", {"team_id": self.team.team_id}).json()["channels"]
        return {row["id"] for row in rows}

    def test_a_new_chat_is_not_in_the_others_list(self):
        as_cleo = self.client_of(self.cleo)
        before = self.start(as_cleo, self.bob)
        self.block(blocked=self.cleo)
        with patch("origin.views.chat.channel_views.push_channel_appeared") as told:
            during = self.start(as_cleo, self.anna)
        self.assertEqual(before.status_code, during.status_code)
        self.assertEqual(shape(before.json()).keys(), shape(during.json()).keys())
        self.assertEqual([str(u) for u in told.call_args.kwargs["user_ids"]], [str(self.cleo.id)])
        chat = during.json()["channel"]["id"]
        self.assertIn(chat, self.listed(as_cleo))
        self.assertNotIn(chat, self.listed(self.as_anna))
        url = f"/api/v3/channels/{chat}/messages/"
        as_cleo.post(url, {"body": said(SECRET)}, format="json")
        self.assertNotIn(chat, self.listed(self.as_anna))
        self.unblock(blocked=self.cleo)
        as_cleo.post(url, {"body": said("hello")}, format="json")
        self.assertIn(chat, self.listed(self.as_anna))
        self.assertNotIn(SECRET, self.as_anna.get(url).content.decode())

    def test_a_removed_chat_does_not_come_back(self):
        ChannelMember.objects.filter(channel=self.dm, user=self.anna).update(
            hidden_at="2026-12-20T00:00:00Z"
        )
        self.block()
        self.send()
        self.assertNotIn(str(self.dm.id), self.listed(self.as_anna))
        self.unblock()
        self.send("hello")
        self.assertIn(str(self.dm.id), self.listed(self.as_anna))


class RoomKeyTests(DirectMessageCase):
    """What genos-sockets is told, and nobody else."""

    def setUp(self):
        super().setUp()
        self.sockets = self.client_of(self.bob, sockets=True)
        self.root = self.send("root", client=self.as_anna)["id"]
        self.open = self.send("open")["id"]

    def calls(self, message_id):
        url = f"/api/v3/messages/{message_id}/"
        words = {"body": said("w"), "body_text": "w"}
        return {
            "edit": lambda c: c.patch(url, words, format="json"),
            "get": lambda c: c.get(url),
            "pin": lambda c: c.post(f"{url}message_pin/"),
            "unpin": lambda c: c.delete(f"{url}message_pin/"),
            "react": lambda c: c.post(f"{url}reactions/", {"emoji": "x"}, format="json"),
            "unreact": lambda c: c.delete(f"{url}reactions/", {"emoji": "x"}, format="json"),
            "delete": lambda c: c.delete(url),
        }

    def keys(self, client, message_id):
        found = {}
        for name, call in self.calls(message_id).items():
            response = call(client)
            data = response.json() if response.content else {}
            found[name] = data.get("_only_to")
            self.assertLess(response.status_code, 300)
            self.assertLessEqual(
                {k for k in data if k.startswith("_")}, {"_only_to", "_v3_activities"}
            )
        return found

    def test_a_withheld_message(self):
        self.block()
        bob = [str(self.bob.id)]
        sent = self.send(client=self.sockets)
        self.assertEqual(sent["_only_to"], bob)
        self.assertTrue(all(v == bob for v in self.keys(self.sockets, self.send()["id"]).values()))
        self.assertFalse(any(self.keys(self.as_bob, self.send()["id"]).values()))
        self.assertNotIn("_only_to", self.send())

    def test_a_delivered_message(self):
        self.assertFalse(any(self.keys(self.sockets, self.send()["id"]).values()))
        self.block()
        keys = self.keys(self.sockets, self.open)
        self.assertEqual({k for k, v in keys.items() if v}, {"edit", "get"})

    def test_the_number_of_replies(self):
        self.send("one", parent_id=self.root)
        self.block()
        self.send(parent_id=self.root)
        url = f"/api/v3/messages/{self.root}/"
        want = {"all": 1, str(self.bob.id): 2}
        for user in (self.anna, self.bob):
            read = self.client_of(user, sockets=True).get(url).json()
            self.assertEqual(read["_reply_counts"], want)
        self.assertNotIn("_reply_counts", self.as_bob.get(url).json())

    def test_a_new_chat(self):
        body = {"team_id": self.team.team_id, "kind": 1, "other_user_id": str(self.anna.id)}
        cleo = self.client_of(self.cleo, sockets=True)
        self.block(blocked=self.cleo)
        for client, told in ((cleo, [str(self.cleo.id)]), (self.client_of(self.cleo), None)):
            data = client.post("/api/v3/channels/", body, format="json").json()
            self.assertEqual(data.get("_only_to"), told)


class ChangeTimeTests(DirectMessageCase):
    """Nothing kept from the other person moves a change time they are shown (MIP-3687): their
    answers are the same before and after, and the sender's own devices still learn of it."""

    def setUp(self):
        super().setUp()
        self.theirs = self.send("root", client=self.as_anna)["id"]
        self.mine = self.send("first words")["id"]
        self.block()
        self.since = timezone.now().isoformat()

    def changed(self, client, since=None):
        response = client.get("/api/v3/channels/changed/", {"since": since or self.since})
        return response.json()["channel_ids"]

    def annas_answers(self):
        """Every read of the chat API as anna, times included."""
        text = self.everything(self.as_anna, [self.theirs, self.mine])
        chat = f"/api/v3/channels/{self.dm.id}"
        for url in (self.url, f"{chat}/threads/"):
            text += self.as_anna.get(url, {"since": self.since}).content.decode()
        text += json.dumps(self.changed(self.as_anna))
        # These three are counted back from the time of the call.
        return re.sub(r'"(server_time|cutoff|since)":"[^"]*"', "", text)

    def bobs_sync(self, since):
        rows = self.as_bob.get(self.url, {"since": since}).json()["data"]["messages"]
        return {row["id"]: row for row in rows}

    def kept(self, message_id, act):
        """Run `act`, which changes `message_id` for bob alone; bob's row of it as synced."""
        before, since = self.annas_answers(), timezone.now().isoformat()
        stored = Message.objects.get(pk=message_id).ts_updated_at
        self.assertEqual(self.changed(self.as_bob, since), [])
        act()
        self.assertEqual(self.annas_answers(), before)
        self.assertEqual(Message.objects.get(pk=message_id).ts_updated_at, stored)
        self.assertEqual(self.changed(self.as_bob, since), [str(self.dm.id)])
        row = self.bobs_sync(since)[message_id]
        self.assertGreater(parse_datetime(row["tsUpdated"]), parse_datetime(since))
        self.assertEqual(self.as_bob.get(f"/api/v3/messages/{message_id}/").json(), row)
        return row

    def test_a_reply_and_taking_it_back(self):
        lost = []
        row = self.kept(self.theirs, lambda: lost.append(self.send(parent_id=self.theirs)["id"]))
        self.assertEqual(row["replyCount"], 1)
        row = self.kept(self.theirs, lambda: self.as_bob.delete(f"/api/v3/messages/{lost[0]}/"))
        self.assertEqual(row["replyCount"], 0)

    def test_an_edit(self):
        for words in ("changed words", "changed again"):
            row = self.kept(self.mine, lambda words=words: self.edit(self.mine, words))
            self.assertEqual(row["bodyText"], words)

    def test_a_file(self):
        def upload():
            response = self.as_bob.post(
                f"/api/v3/messages/{self.mine}/attachments/",
                {"file": SimpleUploadedFile("plan.txt", b"text")},
                format="multipart",
            )
            self.assertEqual(response.status_code, 201, response.content[:200])

        self.assertEqual(len(self.kept(self.mine, upload)["attachments"]), 1)

    def test_the_senders_activity_rows_follow_their_edit(self):
        self.unblock()
        url = f"/api/v3/messages/{self.mine}/reactions/"
        self.assertEqual(self.as_anna.post(url, {"emoji": "x"}, format="json").status_code, 201)
        self.block()
        query = {"team_id": self.team.team_id, "since": timezone.now().isoformat()}
        query["read_state"] = "1"

        def activities(client):
            return client.get("/api/v3/activities/", query).content.decode()

        self.assertNotIn("first words", activities(self.as_bob))
        self.edit(self.mine, "changed words")
        self.assertIn("changed words", activities(self.as_bob))
        self.assertNotIn(self.mine, activities(self.as_anna))

    def test_a_delivered_edit_still_moves_the_time_for_both(self):
        self.unblock()
        self.edit(self.mine, "for both")
        self.assertEqual(self.changed(self.as_anna), [str(self.dm.id)])

    def test_the_search_index_reads_the_chat_again(self):
        since = timezone.now()
        self.edit(self.mine, "changed words")

        def read(user):
            return " ".join(
                chunk.search_text
                for entity in chat_chunker.iter_dm_chunks(since=since, team_id=self.team.team_id)
                for chunk in entity.chunks
                if str(user.id) in chunk.acl_user_ids
            )

        self.assertIn("changed words", read(self.bob))
        self.assertNotIn("changed words", read(self.anna))

    def test_a_file_on_a_reply_leaves_the_two_one_summary(self):
        self.unblock()
        reply = self.send("a reply", parent_id=self.theirs)["id"]
        self.block()

        def summary(user):
            return thread_summary.get_or_generate_thread_summary(
                chat_type=ChannelKind.DM,
                chat_id=str(self.dm.id),
                thread_id=self.theirs,
                team_id=str(self.team.team_id),
                user_id=str(user.id),
            )

        with patch.object(thread_summary, "summarise_thread", return_value=("s", "m")) as asked:
            first = summary(self.anna)
            response = self.as_bob.post(
                f"/api/v3/messages/{reply}/attachments/",
                {"file": SimpleUploadedFile("plan.txt", b"text")},
                format="multipart",
            )
            self.assertEqual(response.status_code, 201, response.content[:200])
            for user in (self.bob, self.anna):
                again = summary(user)
                self.assertFalse(again.generated)
                self.assertEqual(again.fingerprint, first.fingerprint)
        self.assertEqual(asked.call_count, 1)

    def test_a_withheld_reply_edited_and_deleted_leaves_the_others_summary(self):
        self.unblock()
        self.send("a reply", parent_id=self.theirs)
        self.block()

        def summary():
            return thread_summary.get_or_generate_thread_summary(
                chat_type=ChannelKind.DM,
                chat_id=str(self.dm.id),
                thread_id=self.theirs,
                team_id=str(self.team.team_id),
                user_id=str(self.anna.id),
            )

        with patch.object(thread_summary, "summarise_thread", return_value=("s", "m")):
            summary()
            lost = self.send("never delivered", parent_id=self.theirs)["id"]
            self.edit(lost, "edited")
            self.assertFalse(summary().generated)
            self.as_bob.delete(f"/api/v3/messages/{lost}/")
            self.assertFalse(summary().generated)

    def test_an_erased_account_leaves_no_change_time(self):
        def upload():
            return self.as_bob.post(
                f"/api/v3/messages/{self.mine}/attachments/",
                {"file": SimpleUploadedFile("plan.txt", b"text")},
                format="multipart",
            )

        self.assertEqual(upload().status_code, 201)
        undelivered.erase_for_account(self.bob.id)
        self.assertIsNone(Message.objects.get(pk=self.mine).undelivered)

    def test_the_senders_summary_follows_their_next_edit(self):
        self.unblock()
        reply = self.send("a reply", parent_id=self.theirs)["id"]
        self.block()

        def summary():
            return thread_summary.get_or_generate_thread_summary(
                chat_type=ChannelKind.DM,
                chat_id=str(self.dm.id),
                thread_id=self.theirs,
                team_id=str(self.team.team_id),
                user_id=str(self.bob.id),
            ).summary

        with patch.object(
            thread_summary,
            "summarise_thread",
            side_effect=lambda ms, **_: (" ".join(m.text for m in ms), "m"),
        ):
            for words in ("changed words", "changed again"):
                self.edit(reply, words)
                self.assertIn(words, summary())


class AssistantAndSearchTests(DirectMessageCase):
    def ctx(self, user):
        return ToolContext(team_id=str(self.team.team_id), user_id=str(user.id))

    def test_the_assistant_reads_what_its_person_reads(self):
        first = self.send("first words")["id"]
        self.block()
        self.edit(first, "changed words")
        lost = self.send(body=[*said(SECRET), *mention(self.anna)])["id"]
        self.send("a reply", parent_id=lost)
        self.unblock()
        chat = {"chat_id": str(self.dm.id)}
        for user, sees in ((self.anna, False), (self.bob, True)):
            read = json.dumps(FETCH_CHAT_THREAD.run(chat, self.ctx(user)))
            self.assertEqual(SECRET in read, sees)
            self.assertEqual("changed words" in read, sees)
            self.assertEqual("first words" in read, not sees)
        thread = FETCH_CHAT_THREAD.run({**chat, "thread_id": lost}, self.ctx(self.anna))
        self.assertEqual(thread["messages"], [])
        self.assertEqual(LIST_MY_MENTIONS.run({}, self.ctx(self.anna))["mentions"], [])
        at = {
            u.username: LIST_MY_CHATS.run({}, self.ctx(u))["chats"][0]["last_message_at"]
            for u in (self.anna, self.bob)
        }
        self.assertLess(at["anna"], at["bob"])

    def chunks(self, user, since=None):
        found = {}
        for entity in chat_chunker.iter_dm_chunks(since=since, team_id=self.team.team_id):
            for chunk in entity.chunks:
                if str(user.id) in chunk.acl_user_ids:
                    found[chunk.chunk_id] = f"{chunk.search_text} {chunk.snippet_text}"
        return found

    def test_the_search_index(self):
        first = self.send("first words")
        plain = self.chunks(self.anna)
        self.assertEqual(plain, self.chunks(self.bob))
        self.block()
        self.edit(first["id"], "changed words")
        self.send()
        root = self.send("next", client=self.as_anna)["id"]
        self.send("hidden reply", parent_id=root)
        for since in (None, parse_datetime(first["tsSent"])):
            anna, bob = (self.chunks(u, since) for u in (self.anna, self.bob))
            self.assertFalse(set(anna) & set(bob))
            self.assertNotIn(SECRET, " ".join(anna.values()))
            self.assertNotIn("changed words", " ".join(anna.values()))
            self.assertNotIn("hidden reply", " ".join(anna.values()))
            self.assertIn(SECRET, " ".join(bob.values()))
            self.assertIn("hidden reply", " ".join(bob.values()))
            self.assertNotIn("first words", " ".join(bob.values()))
            self.assertLessEqual(set(plain), {shown_chunk_id(c) for c in anna})
            self.assertTrue(all(len(c) <= 255 for c in (*anna, *bob)))
        # Somebody who left the chat finds nothing of it any more, their own messages included.
        ChannelMember.objects.filter(user=self.bob).update(is_deleted=True)
        self.assertEqual(self.chunks(self.bob), {})
        self.assertEqual(self.chunks(self.anna), anna)
        ChannelMember.objects.update(is_deleted=True)
        entities = list(chat_chunker.iter_dm_chunks(team_id=self.team.team_id))
        self.assertEqual([e.chunks for e in entities], [[]] * 2)

    def test_a_summary_is_not_shared_across_the_two(self):
        root = self.send("root", client=self.as_anna)["id"]
        self.send("open reply", parent_id=root)
        self.block()
        self.send(parent_id=root)

        def ask(user):
            return thread_summary.get_or_generate_thread_summary(
                chat_type=ChannelKind.DM,
                chat_id=str(self.dm.id),
                thread_id=root,
                team_id=str(self.team.team_id),
                user_id=str(user.id),
            )

        with patch.object(
            thread_summary,
            "summarise_thread",
            side_effect=lambda ms, **_: (" ".join(m.text for m in ms), "m"),
        ):
            for _ in range(2):
                self.assertNotIn(SECRET, ask(self.anna).summary)
                bob = ask(self.bob)
                self.assertIn(SECRET, bob.summary)
            self.assertFalse(bob.generated)
        source = [{"entity_type": "chat", "chat_id": str(self.dm.id), "thread_id": root}]
        self.assertTrue(removed_since(source, bob.last_updated))

    def test_a_reply_emptied_for_one_keeps_their_summary_apart(self):
        root = self.send("root", client=self.as_anna)["id"]
        self.send("open reply", parent_id=root)
        reply = self.send("to be emptied", parent_id=root)["id"]
        self.block()
        self.edit(reply, "")

        def ask(user):
            return thread_summary.get_or_generate_thread_summary(
                chat_type=ChannelKind.DM,
                chat_id=str(self.dm.id),
                thread_id=root,
                team_id=str(self.team.team_id),
                user_id=str(user.id),
            )

        with patch.object(
            thread_summary,
            "summarise_thread",
            side_effect=lambda ms, **_: (" ".join(m.text for m in ms), "m"),
        ) as asked:
            self.assertNotIn("to be emptied", ask(self.bob).summary)
            self.assertFalse(ThreadSummary.objects.filter(thread_id=root).exists())
            self.assertIn("to be emptied", ask(self.anna).summary)
            for user in (self.bob, self.anna):
                self.assertFalse(ask(user).generated)
        self.assertEqual(asked.call_count, 2)


class RestTests(DirectMessageCase):
    def test_the_export_of_an_account(self):
        first = self.send("first words")["id"]
        self.block()
        self.send()
        self.edit(first, "changed words")
        bob, anna = (json.dumps(build_export(u), default=str) for u in (self.bob, self.anna))
        self.assertIn(SECRET, bob)
        self.assertIn("changed words", bob)
        self.assertNotIn(SECRET, anna)

    def test_a_live_push_goes_to_the_sender_only(self):
        self.block()
        lost = Message.all_rows.get(pk=self.send()["id"])
        with (
            patch.object(realtime_push.after_save, "submit") as submit,
            self.captureOnCommitCallbacks(execute=True),
        ):
            realtime_push.push_message(lost, realtime_push.CREATED)
        payload, path = submit.call_args.args[3], submit.call_args.args[4]
        self.assertEqual(path, realtime_push.OWN_MESSAGE_PATH)
        self.assertEqual(payload["userId"], str(self.bob.id))

    def test_a_deleted_account_takes_them_along(self):
        root = self.send("root", client=self.as_anna)["id"]
        self.block()
        lost = Message.all_rows.get(pk=self.send(parent_id=root)["id"])
        MessageAttachment.objects.create(
            message=lost, uploader=self.bob, file=ContentFile(b"x", name="x.txt")
        )
        delete_account(self.bob)
        self.assertFalse(Message.all_rows.filter(withheld=True).exists())
        self.assertIsNone(Message.objects.get(pk=root).undelivered)

    def test_the_search_index_drops_what_a_deleted_account_kept(self):
        self.block()
        self.send()
        ids = {
            who.username: own_chunk_id(str(who.id), f"chat:dm:{self.dm.id}:message:1")
            for who in (self.anna, self.bob)
        }
        for chunk_id in ids.values():
            RagChunk.objects.create(
                chunk_id=chunk_id,
                entity_type="chat",
                entity_id=f"dm:{self.dm.id}",
                chunk_type="message",
                team_id=self.team.team_id,
                text_hash="x",
            )
        with (
            patch("origin.search_engine.purge.purge_chunks") as purge,
            self.captureOnCommitCallbacks(execute=True),
        ):
            undelivered.erase_for_account(self.bob.id)
        self.assertEqual([c.args[0] for c in purge.call_args_list], [[ids["bob"]]])
        self.assertTrue(SearchAclDirty.objects.filter(scope_id=str(self.dm.id)).exists())

    def test_a_deleted_name_leaves_the_senders_own_version(self):
        first = self.send("first words")["id"]
        self.block()
        text = f"hi @{self.anna.username}"
        body = {"body": mention(self.anna), "body_text": text}
        self.as_bob.patch(f"/api/v3/messages/{first}/", body, format="json")
        kept = lambda: Message.all_rows.get(pk=first).undelivered["text"]["body_text"]  # noqa: E731
        self.assertEqual(kept(), text)
        delete_account(self.anna)
        self.assertEqual(kept(), "hi @Deleted user")

    def test_upkeep_sees_every_row(self):
        root = self.send("root", client=self.as_anna)["id"]
        self.block()
        lost = self.send(parent_id=root)["id"]
        self.as_anna.delete(f"/api/v3/messages/{root}/")
        long_ago = "2026-01-01T00:00:00Z"
        Message.all_rows.filter(pk=root).update(deleted_at=long_ago, ts_updated_at=long_ago)
        tombstone_prune.prune(apply=True)
        self.assertTrue(Message.all_rows.filter(pk=lost).exists())
        self.assertEqual(undelivered.erase_for_account(self.bob.id), [])

    def test_a_person_who_only_got_withheld_messages_met_nobody(self):
        self.block()
        lost = self.send()["id"]
        with self.assertRaises(ToolError):
            FETCH_CHAT_THREAD.run(
                {"chat_id": str(self.dm.id), "before": lost},
                ToolContext(team_id=str(self.team.team_id), user_id=str(self.anna.id)),
            )


class CostTests(DirectMessageCase):
    def count(self, call):
        call()
        with CaptureQueriesContext(connection) as seen:
            call()
        return len(seen)

    def test_queries(self):
        for _ in range(3):
            self.send("x")
        mine = self.send("mine")["id"]
        calls = {
            "read": lambda: self.as_bob.get(self.url),
            "send": self.send,
            "edit": lambda: self.edit(mine, "y"),
        }
        off = {}
        with override_settings(REPORT_AND_BLOCK_ENABLED=False):
            for name, call in calls.items():
                off[name] = self.count(call)
        on = {name: self.count(call) for name, call in calls.items()}
        # A send asks who blocks the sender once for delivery and twice for the feed rows.
        self.assertEqual({k: on[k] - off[k] for k in calls}, {"read": 0, "send": 3, "edit": 1})
        self.block()
        read = self.count(calls["read"])
        for _ in range(5):
            self.send("more")
        self.assertEqual(self.count(calls["read"]), read)
        self.assertEqual(Channel.objects.count(), 1)
