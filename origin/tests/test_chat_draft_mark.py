"""The AI mark on a chat draft its owner sends unchanged (MIP-3520).

The web app points at the draft in `metadata.draftId`. The server compares the sent text with the
stored draft: the same text carries the mark of the app that wrote the draft, anything else carries
none, and the draft is discarded either way.

`fixtures/chat_draft_editor_bodies.json` holds what the web app's own composer sent: `draft` is
what `create_chat_draft` stores for two markdown messages, `sent` is the composer's document after
"Use" on each (and after edits made with the editor's own functions), captured in genos-frontend.
"""

from __future__ import annotations

import copy
import json
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from origin.middleware.current_user import via_override
from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.unified_models import Message
from origin.services import chat_drafts, chat_messages
from origin.tests import test_chat_drafts
from origin.tests.test_chat_drafts import _Base

BODIES = json.loads(
    (Path(__file__).parent / "fixtures" / "chat_draft_editor_bodies.json").read_text()
)

# The same words, mentions and links as the draft.
UNCHANGED = ("sent", "restored", "retyped", "bolded", "blankLines")
CHANGED = (
    "wordAdded",
    "letterChanged",
    "wordRemoved",
    "mentionRemoved",
    "mentionTyped",
    "linkTargetChanged",
    "linkAdded",
    "listKindChanged",
    "ticked",
    "lineRemoved",
    "imageAdded",
)


def _paragraph(*content):
    return {"type": "paragraph", "content": list(content), "children": []}


def _text(text):
    return {"type": "text", "text": text, "styles": {}}


def _link(href, label):
    return {"type": "link", "href": href, "content": [_text(label)]}


@override_settings(CHAT_DRAFTS_ENABLED=True)
class _MarkBase(_Base):
    def setUp(self):
        super().setUp()
        self.key = self._key()

    def _key(self):
        from origin.models.common.api_key_models import ApiKey, hash_key

        return ApiKey.objects.create(
            user=self.user, name="k", key_hash=hash_key("gnos_mark"), prefix="gnos_mark"
        )

    def _draft(self, body=None, *, channel=None, app="claude", **kwargs):
        kwargs.setdefault("api_key", self.key)
        return chat_drafts.save_draft(
            self.user,
            channel or self.channel,
            body=copy.deepcopy(BODIES["draft"]["plain"] if body is None else body),
            body_text="x",
            app=app,
            **kwargs,
        ).draft

    def _send(self, body=None, *, draft=None, channel=None, user=None, **payload):
        self.authenticate(user or self.user)
        payload["body"] = BODIES["sent"]["plain:sent"] if body is None else body
        if draft is not None:
            payload["metadata"] = {"draftId": str(getattr(draft, "pk", draft))}
        resp = self.client.post(
            reverse("v3_messages_delta", args=[(channel or self.channel).id]),
            payload,
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.data

    def _via(self, data):
        return (data["metadata"] or {}).get("via")

    def _kept(self, draft):
        return ChatDraft.objects.filter(pk=draft.pk).exists()


class UnchangedTests(_MarkBase):
    def test_what_the_composer_sends_for_an_unchanged_draft_is_marked(self):
        for name in ("plain", "rich"):
            for variant in UNCHANGED:
                key = f"{name}:{variant}"
                if key not in BODIES["sent"]:
                    continue
                with self.subTest(key):
                    draft = self._draft(BODIES["draft"][name])
                    data = self._send(BODIES["sent"][key], draft=draft)
                    self.assertEqual(self._via(data), {"kind": "api_key", "app": "claude"})
                    self.assertFalse(self._kept(draft))
                    stored = Message.objects.get(id=data["id"]).metadata
                    self.assertEqual(stored, {"via": {"kind": "api_key", "app": "claude"}})

    def test_a_changed_text_is_not_marked_and_the_draft_is_discarded(self):
        for variant in CHANGED:
            with self.subTest(variant):
                draft = self._draft(BODIES["draft"]["rich"])
                data = self._send(BODIES["sent"][f"rich:{variant}"], draft=draft)
                self.assertIsNone(self._via(data))
                self.assertEqual(Message.objects.get(id=data["id"]).metadata, {})
                self.assertFalse(self._kept(draft))
        with self.subTest("plain:wordAdded"):
            draft = self._draft()
            self.assertIsNone(self._via(self._send(BODIES["sent"]["plain:wordAdded"], draft=draft)))

    def test_an_address_the_editor_turned_into_a_link_is_the_same_text(self):
        draft = self._draft([_paragraph(_text("See www.example.org and https://a.example/x."))])
        sent = _paragraph(
            _text("See "),
            _link("https://www.example.org", "www.example.org"),
            _text(" and "),
            _link("https://a.example/x", "https://a.example/x"),
            _text("."),
        )
        self.assertIsNotNone(self._via(self._send([sent], draft=draft)))

    def test_a_link_that_reads_as_one_address_and_opens_another_is_a_change(self):
        draft = self._draft([_paragraph(_text("See www.example.org"))])
        sent = _paragraph(_text("See "), _link("https://other.example", "www.example.org"))
        self.assertIsNone(self._via(self._send([sent], draft=draft)))

    def test_what_the_comparison_cannot_read_is_a_change(self):
        chip = {"type": "customEmoji", "props": {"name": "ok"}}
        for name, body in (
            ("unknown inline", [_paragraph(_text("hi"), chip)]),
            ("unknown block", [{"type": "heading", "content": [_text("hi")]}]),
            ("not a block", ["hi"]),
        ):
            with self.subTest(name):
                draft = self._draft([_paragraph(_text("hi"))])
                self.assertIsNone(self._via(self._send(body, draft=draft)))
                self.assertFalse(self._kept(draft))


class MarkTests(_MarkBase):
    def test_the_mark_is_the_app_that_wrote_the_draft(self):
        connection = self._connection()
        cases = (
            ({"api_key": None, "mcp_connection": connection}, "claude", "oauth"),
            ({"api_key": None, "mcp_connection": connection}, "chatgpt", "oauth"),
            ({"api_key": None, "mcp_connection": connection}, "", "oauth"),
            ({}, "", "api_key"),
            ({}, "made-up", "api_key"),
        )
        for credential, app, kind in cases:
            with self.subTest(app=app, kind=kind):
                draft = self._draft(app=app, **credential)
                expected = {"kind": kind}
                if app in ("claude", "chatgpt"):
                    expected["app"] = app
                self.assertEqual(self._via(self._send(draft=draft)), expected)

    def _connection(self):
        return test_chat_drafts.ErasingTests._connection(self)

    def test_a_threads_draft_marks_the_reply_in_that_thread(self):
        root = self._message(self.channel)
        draft = self._draft(thread_root=root)
        data = self._send(draft=draft, parent_id=str(root.id))
        self.assertIsNotNone(self._via(data))
        self.assertFalse(self._kept(draft))

    def test_a_client_cannot_name_a_mark_of_its_own(self):
        draft = self._draft()
        self.authenticate()
        data = self._send(
            BODIES["sent"]["plain:wordAdded"],
            metadata={"draftId": str(draft.pk), "via": {"kind": "oauth", "app": "chatgpt"}},
        )
        self.assertIsNone(self._via(data))

    def test_a_resend_returns_the_marked_message(self):
        draft = self._draft()
        first = self._send(draft=draft, correlation_id="c-1")
        again = self._send(draft=draft, correlation_id="c-1")
        self.assertEqual(again["id"], first["id"])
        self.assertIsNotNone(self._via(again))


class NotThisDraftTests(_MarkBase):
    def _assert_sent_without_mark(self, draft, **send):
        data = self._send(draft=draft, **send)
        self.assertIsNone(self._via(data))
        self.assertEqual(Message.objects.get(id=data["id"]).metadata, {})

    def test_another_chats_draft(self):
        other = self._channel("Other", self.user, self.user2)
        draft = self._draft(channel=other)
        self._assert_sent_without_mark(draft)
        self.assertTrue(self._kept(draft))

    def test_the_chats_draft_sent_in_a_thread_and_a_threads_sent_in_the_chat(self):
        root = self._message(self.channel)
        chat_draft = self._draft()
        thread_draft = self._draft(thread_root=root)
        self._assert_sent_without_mark(chat_draft, parent_id=str(root.id))
        self._assert_sent_without_mark(thread_draft)
        self.assertTrue(self._kept(chat_draft))
        self.assertTrue(self._kept(thread_draft))

    def test_another_persons_draft(self):
        draft = self._draft()
        self._assert_sent_without_mark(draft, user=self.user2)
        self.assertTrue(self._kept(draft))

    def test_an_expired_draft(self):
        draft = self._draft()
        ChatDraft.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self._assert_sent_without_mark(draft)

    def test_an_id_that_names_no_draft(self):
        draft = self._draft()
        for value in (uuid.uuid4(), "nope", "", None, 7, ["x"], {"a": 1}):
            with self.subTest(value=value):
                data = self._send(metadata={"draftId": value})
                self.assertIsNone(self._via(data))
                self.assertEqual(Message.objects.get(id=data["id"]).metadata, {})
        self.assertTrue(self._kept(draft))

    def test_a_write_an_ai_app_makes_keeps_its_own_mark_and_the_draft(self):
        draft = self._draft()
        with via_override({"kind": "oauth", "app": "chatgpt", "connection_id": "c"}):
            sent = chat_messages.send_message(
                self.user,
                self.channel.id,
                body=BODIES["sent"]["plain:sent"],
                metadata={"draftId": str(draft.pk)},
            )
        self.assertEqual(sent.message.metadata, {"via": {"kind": "oauth", "app": "chatgpt"}})
        self.assertTrue(self._kept(draft))


class FailureTests(_MarkBase):
    def test_a_failure_while_reading_the_draft_sends_without_a_mark(self):
        draft = self._draft()
        with (
            mock.patch.object(chat_drafts, "waiting_drafts", side_effect=RuntimeError("boom")),
            self.assertLogs("origin.services.chat_drafts", "ERROR") as logs,
        ):
            data = self._send(draft=draft)
        self.assertIsNone(self._via(data))
        self.assertNotIn("check the build", "\n".join(logs.output))

    def test_a_failure_while_discarding_keeps_the_message_and_its_mark(self):
        draft = self._draft()
        with (
            mock.patch.object(chat_drafts, "discard", side_effect=RuntimeError("boom")),
            self.assertLogs("origin.services.chat_drafts", "ERROR"),
        ):
            data = self._send(draft=draft)
        self.assertIsNotNone(self._via(data))
        self.assertTrue(Message.objects.filter(id=data["id"]).exists())

    def test_a_refused_send_keeps_the_draft(self):
        draft = self._draft()
        self.authenticate()
        resp = self.client.post(
            reverse("v3_messages_delta", args=[self.channel.id]),
            {"body": "not blocks", "metadata": {"draftId": str(draft.pk)}},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(self._kept(draft))


class SwitchOffMarkTests(_Base):
    def test_a_send_is_as_it_was(self):
        draft = chat_drafts.save_draft(
            self.user, self.channel, body=BODIES["draft"]["plain"], body_text="x", app="claude"
        ).draft
        self.authenticate()
        metadata = {"draftId": str(draft.pk)}
        resp = self.client.post(
            reverse("v3_messages_delta", args=[self.channel.id]),
            {"body": BODIES["sent"]["plain:sent"], "metadata": metadata},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(Message.objects.get(id=resp.data["id"]).metadata, metadata)
        self.assertTrue(ChatDraft.objects.filter(pk=draft.pk).exists())
