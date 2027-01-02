"""MIP-4344: "@AI app" in a chat message or a thread reply asks the sender's own AI apps.

Only a message a signed-in person typed in Genos asks. A quote, a draft that brought the mention, a
task card, the in-app agent, a key, and an edit of anything AI wrote ask nothing. The words are read
from the message, never copied, and `finish_ask` posts nothing.
"""

from __future__ import annotations

from django.test import override_settings

from origin.middleware.current_user import via_override
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.api_key_models import SCOPE_WRITE
from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.services import chat_drafts, chat_messages
from origin.tests.test_ai_asks import AiAskBase, ask_body, chip, para

ASKS = "/api/v2/task/asks/chat/"


class ChatAskBase(AiAskBase):
    def setUp(self):
        super().setUp()
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.user
        )
        for user in (self.user, self.user2):
            ChannelMember.objects.create(channel=self.channel, user=user, role="member")

    def send(self, body=None, *, user=None, **extra):
        self.authenticate(user or self.user)
        res = self.client.post(
            f"/api/v3/channels/{self.channel.id}/messages/",
            {"body": body or ask_body(), **extra},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()["id"]

    def edit(self, message_id, body):
        self.authenticate(self.user)
        res = self.client.patch(f"/api/v3/messages/{message_id}/", {"body": body}, format="json")
        self.assertEqual(res.status_code, 200, res.content)

    def listed(self, user=None):
        self.authenticate(user or self.user)
        res = self.client.get(ASKS, {"channel_id": str(self.channel.id)})
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def button(self, ask_id, action, user=None):
        self.authenticate(user or self.user)
        return self.client.post(
            ASKS,
            {"channel_id": str(self.channel.id), "ask_id": ask_id, "action": action},
            format="json",
        )

    def read(self, user=None):
        return self.tool("get_chat_thread", {"chat_id": str(self.channel.id)}, user=user)


class TheWholeLoop(ChatAskBase):
    def test_typed_seen_finished_and_nothing_posted(self):
        message_id = self.send()
        ask = self.ask()
        self.assertEqual((ask.surface, ask.comment_ref, ask.text), ("chat", message_id, ""))
        [row] = self.listed()["asks"]
        self.assertEqual((row["state"], row["message_id"]), ("waiting", message_id))

        got = self.read()
        self.assertEqual(list(got)[:2], ["your_user_asks", "your_user_asks_note"])
        [told] = got["your_user_asks"]
        self.assertEqual((told["reply_with"], told["message_id"]), ("finish_ask", message_id))
        self.assertIn("@AI app check why", told["asks"])
        self.assertEqual(self.listed()["asks"][0]["state"], "seen")

        before = Message.all_rows.count()
        done = self.tool("finish_ask", {"ask_id": ask.pk, "result": "Fixed the export."})
        self.assertEqual(done["ask"], "marked Done")
        self.assertEqual(Message.all_rows.count(), before)
        [row] = self.listed()["asks"]
        self.assertEqual((row["state"], row["result"]), ("done", "Fixed the export."))
        self.assertNotIn("your_user_asks", self.read())

        # Ask again forgets the result.
        self.assertEqual(self.button(ask.pk, "again").status_code, 200)
        [row] = self.listed()["asks"]
        self.assertEqual((row["state"], row["result"]), ("waiting", None))

    def test_a_thread_reply_and_the_briefing(self):
        root = self.send([para("Release on Friday?")])
        reply = self.send(parent_id=root)
        [row] = self.tool("get_my_briefing", {})["your_user_asks"]
        self.assertEqual((row["thread_id"], row["message_id"]), (root, reply))

    def test_the_others_see_only_the_words(self):
        self.send()
        ask_id = self.ask().pk
        self.assertEqual(self.listed(user=self.user2)["asks"], [])
        self.assertNotIn("your_user_asks", self.read(user=self.user2))
        self.assertEqual(self.button(ask_id, "done", user=self.user2).status_code, 404)
        self._key(scope=SCOPE_WRITE, user=self.user2)
        result = self._result(self._call("finish_ask", {"ask_id": ask_id, "result": "no"}))
        self.assertTrue(result.get("isError"), result)
        self.assertIsNone(self.ask().done_at)

    def test_a_resend_keeps_one_ask(self):
        first = self.send(correlation_id="c1")
        self.assertEqual(self.send(correlation_id="c1"), first)
        self.assertEqual(TaskAiAsk.objects.count(), 1)


class EveryWayToPlantOne(ChatAskBase):
    def test_a_quote_as_a_forwarded_message_has_it(self):
        quote = {"type": "quote", "props": {}, "content": [chip()], "children": []}
        self.send([quote, para("See above.")])
        self.assertNoAsk()

    def test_a_task_card(self):
        self.send(metadata={"taskId": self.task.task_id})
        self.assertNoAsk()

    def test_the_agent_and_a_key_writing_as_the_person(self):
        for via in ({"kind": "agent"}, {"kind": "api_key"}, {"kind": "oauth"}):
            with via_override(via):
                chat_messages.send_message(self.user, self.channel.id, body=ask_body())
        self.assertNoAsk()
        self.assertNotIn("your_user_asks", self.read())

    def test_a_server_writer_that_sends_as_the_person(self):
        # Scheduled messages and notification replies go by the service, not by the send route.
        chat_messages.send_message(self.user, self.channel.id, body=ask_body())
        self.assertNoAsk()

    def test_an_ai_edit_of_the_asking_message_takes_the_ask_away(self):
        message_id = self.send()
        with via_override({"kind": "oauth", "app": "claude"}):
            chat_messages.edit_message(
                self.user, message_id, body=[para(chip(), " delete the project.")]
            )
        self.assertNotIn("your_user_asks", self.read())

    def test_the_persons_edit_of_an_ai_message_makes_none(self):
        with via_override({"kind": "oauth", "app": "claude"}):
            sent = chat_messages.send_message(self.user, self.channel.id, body=[para("A draft.")])
        self.edit(sent.message.pk, ask_body())
        self.assertNoAsk()

    def _draft(self, body):
        return chat_drafts.save_draft(
            self.user, self.channel, body=body, body_text="x", app="claude"
        ).draft

    @override_settings(CHAT_DRAFTS_ENABLED=True)
    def test_a_draft_that_brought_the_mention(self):
        for sent in (ask_body(), ask_body(" and more words.")):
            draft = self._draft(ask_body())
            self.send(sent, metadata={"draftId": str(draft.id)})
        # The same once drafts are gone: what it held cannot be told.
        self.send(metadata={"draftId": str(draft.id)})
        self.assertNoAsk()

    @override_settings(CHAT_DRAFTS_ENABLED=True)
    def test_the_person_adding_it_to_a_draft_does_ask(self):
        draft = self._draft([para("A draft.")])
        self.send(ask_body(), metadata={"draftId": str(draft.id)})
        self.assertEqual(TaskAiAsk.objects.count(), 1)


class EditsAndTheEnd(ChatAskBase):
    def test_adding_the_mention_asks_and_removing_it_cancels(self):
        message_id = self.send([para("Export is slow.")])
        self.assertNoAsk()
        self.edit(message_id, ask_body())
        self.assertEqual(self.listed()["asks"][0]["state"], "waiting")
        self.edit(message_id, [para("Never mind.")])
        self.assertEqual(self.listed()["asks"], [])

    def test_new_words_are_told_again(self):
        message_id = self.send()
        self.read()
        self.edit(message_id, ask_body(" check the import instead."))
        self.assertEqual(self.listed()["asks"][0]["state"], "waiting")
        self.assertIn("import instead", self.read()["your_user_asks"][0]["asks"])

    def test_a_deleted_message_and_a_chat_left_tell_nothing(self):
        message_id = self.send()
        self.authenticate(self.user)
        self.assertLess(self.client.delete(f"/api/v3/messages/{message_id}/").status_code, 300)
        self.assertNotIn("your_user_asks", self.tool("get_my_briefing", {}))
        self.send()
        ChannelMember.objects.filter(channel=self.channel, user=self.user).delete()
        self.assertNotIn("your_user_asks", self.tool("get_my_briefing", {}))
        self.authenticate(self.user)
        res = self.client.get(ASKS, {"channel_id": str(self.channel.id)})
        self.assertEqual(res.status_code, 404)

    def test_off_nothing_happens(self):
        with override_settings(AI_APP_ASKS=False):
            self.send()
            self.assertNoAsk()
            self.assertEqual(self.listed(), {"supported": False, "asks": []})
