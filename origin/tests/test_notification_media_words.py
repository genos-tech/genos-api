"""A notification about a message with no text says what came (MIP-4186)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.models.common.notification_models import (
    EmailNotificationEvent,
    NotificationPreference,
    PushSubscription,
)
from origin.services import message_reminders, webpush_dispatch
from origin.services.email_enqueue import enqueue_email_for_message
from origin.services.message_words import Said, words_of
from origin.tests.test_app_push import PhonePushBase, opened
from origin.tests.test_base import BaseAPITestCase


def para(*inline, children=None):
    return {
        "type": "paragraph",
        "content": [{"type": "text", "text": t} if isinstance(t, str) else t for t in inline],
        "children": children or [],
    }


def block(kind, url="/media/a.png", **props):
    return {"type": kind, "props": {"url": url, **props}, "children": []}


PHOTO = block("image", name="shot.png")
GIF = block("image", url="https://media.giphy.com/x/giphy.gif?cid=1", name="Yes GIF")
VIDEO = block("video", url="/media/v.mp4")
PDF = block("file", url="/media/q.pdf", name="report.pdf")


def message(*blocks, text="", **extra):
    return SimpleNamespace(body=list(blocks), body_text=text, **extra)


def said(*blocks, language="en", text=""):
    words = words_of(message(*blocks, text=text))
    return words.in_language(language) if isinstance(words, Said) else words


class WordsTests(SimpleTestCase):
    def test_each_kind(self):
        self.assertEqual(said(PHOTO), "Photo")
        self.assertEqual(said(GIF), "GIF")
        self.assertEqual(said(VIDEO), "Video")
        self.assertEqual(said(block("audio", url="/media/a.mp3")), "Audio")
        self.assertEqual(said(PDF), "File: report.pdf")

    def test_the_seven_languages(self):
        expected = {
            "en": "2 photos, Video",
            "ja": "写真2枚、動画",
            "es": "2 fotos, Video",
            "fr": "2 photos, Vidéo",
            "zh": "2张照片、视频",
            "hi": "2 फ़ोटो, वीडियो",
            "ar": "صور: 2، فيديو",
        }
        for language, words in expected.items():
            with self.subTest(language=language):
                self.assertEqual(said(PHOTO, PHOTO, VIDEO, language=language), words)

    def test_a_language_we_do_not_have_reads_english(self):
        for language in (None, "", "de", "EN-us"):
            with self.subTest(language=language):
                self.assertEqual(said(PHOTO, language=language), "Photo")
        self.assertEqual(said(PHOTO, language="ja-JP"), "写真")

    def test_an_address_that_cannot_be_read_still_says_what_came(self):
        self.assertEqual(said(block("image", url="http://[")), "Photo")

    def test_a_file_without_a_name_is_named_by_its_address(self):
        self.assertEqual(said(block("file", url="/media/x/Q3%20plan.pdf")), "File: Q3 plan.pdf")
        self.assertEqual(said(PDF, language="ja"), "ファイル：report.pdf")

    def test_text_beside_a_picture_is_the_text(self):
        # The stored line of a message that begins with its picture is the file's label, in the
        # sender's language; the text stands below.
        self.assertEqual(said(PHOTO, para("Look at this"), text="写真: shot.png"), "Look at this")
        self.assertEqual(said(para("Here"), PHOTO, text="Here"), "Here")

    def test_a_gif_after_the_empty_line_of_the_cursor(self):
        self.assertEqual(said(para(), GIF), "GIF")

    def test_a_nested_picture_counts(self):
        self.assertEqual(said(para(children=[PHOTO])), "Photo")

    def test_text_below_an_empty_first_line(self):
        self.assertEqual(said(para(), para("Second line")), "Second line")

    def test_a_task_chip_is_read_by_its_id_not_its_title(self):
        chip = {"type": "hashTask", "props": {"displayId": "ABC-1", "title": "Secret"}}
        self.assertEqual(said(PHOTO, para("See ", chip)), "See #ABC-1")

    def test_an_empty_placeholder_is_not_a_photo(self):
        self.assertEqual(said({"type": "image", "props": {"url": ""}}, text="hi"), "hi")

    def test_a_stored_line_stays_as_it_is(self):
        self.assertEqual(said(para("full text"), text="stored"), "stored")
        self.assertEqual(words_of(SimpleNamespace(body_text="hello")), "hello")
        self.assertEqual(words_of(message()), "")

    def test_only_empty_lines_is_an_attachment_sent_after_the_message(self):
        self.assertEqual(said(para(), language="ja"), "添付ファイル")

    def test_a_long_file_name_is_cut(self):
        words = webpush_dispatch._words_of(message(block("file", name="a" * 500 + ".pdf")))
        self.assertLessEqual(len(words), webpush_dispatch._PREVIEW_MAX)


class MediaPushTests(PhonePushBase):
    def setUp(self):
        super().setUp()
        self.user.language = "fr"
        self.user.save(update_fields=["language"])

    def photo(self):
        message = self.message()
        message.body, message.body_text = [PHOTO, PHOTO], ""
        return message

    def test_the_browser_reads_the_account_language_and_the_phone_its_own(self):
        self.browser("https://example.com/push")
        self.register(token="ef" * 32, language="ja")
        self.push(self.photo())
        self.assertEqual(self.web[0]["payload"]["body"], "2 photos")
        bodies = sorted(opened(sent["payload"])["body"] for sent in self.phones)
        self.assertEqual(bodies, sorted(["2 photos", "写真2枚"]))

    def test_the_account_language_in_the_browser(self):
        self.user.language = "es"
        self.user.save(update_fields=["language"])
        self.browser("https://example.com/push")
        self.push(self.photo())
        self.assertEqual(self.web[0]["payload"]["body"], "2 fotos")


@override_settings(EMAIL_NOTIFICATIONS_ENABLED=True)
class MediaEmailAndReminderTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.user2.language = "ja"
        self.user2.save(update_fields=["language"])
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Design", owner=self.user
        )
        for user in (self.user, self.user2):
            ChannelMember.objects.create(channel=self.channel, user=user)

    def photo(self, body=None):
        return Message.objects.create(
            channel=self.channel,
            sender=self.user,
            seq=1,
            body=body if body is not None else [PHOTO],
            body_text="",
        )

    def test_the_email_of_a_message_is_in_the_readers_language(self):
        NotificationPreference.objects.create(
            user=self.user2, category_settings={"email:chats": True}
        )
        enqueue_email_for_message(self.photo(), [self.user2.id])
        self.assertEqual(EmailNotificationEvent.objects.get().body, "写真")

    def test_files_attached_to_the_message_are_named(self):
        message = self.photo(body=[para()])
        MessageAttachment.objects.create(
            message=message, uploader=self.user, mime="application/pdf", original_name="a.pdf"
        )
        self.assertEqual(words_of(message).in_language("en"), "File: a.pdf")

    def test_the_reminder_card_and_notification_say_what_came(self):
        message = self.photo()
        reminder = SimpleNamespace(
            id=uuid.uuid4(),
            user=self.user2,
            remind_at=message.ts_sent_at,
            ts_created_at=message.ts_sent_at,
        )
        body, optionals = message_reminders._card(message, reminder)
        self.assertEqual((body["text"], optionals["preview"]), ("写真", "写真"))
        words = message_reminders._push_words(message, optionals["preview"])
        self.assertEqual(words.in_language("ar"), "صورة")

    def test_a_thread_reply_with_a_video_is_pushed_in_words(self):
        PushSubscription.objects.create(
            user=self.user2, endpoint="https://example.com/r", p256dh="p", auth="a"
        )
        url = reverse("v3_messages_delta", args=[self.channel.id])
        self.authenticate(self.user2)
        root = self.client.post(url, {"body": [para("root")], "body_text": "root"}, format="json")
        self.authenticate(self.user)
        self.user.language = "ja"
        with (
            mock.patch.object(webpush_dispatch, "vapid_configured", return_value=True),
            mock.patch.object(webpush_dispatch, "send_web_push") as send,
            mock.patch.object(
                webpush_dispatch._executor, "submit", side_effect=lambda fn, **k: fn(**k)
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(
                url,
                {"body": [VIDEO], "body_text": "", "parent_id": root.data["id"]},
                format="json",
            )
        self.assertEqual(send.call_args.kwargs["payload"]["body"], "動画")
