"""The short words of an @mention (Ken, 2026-12-27): "Aoi mentioned you" wherever it happened,
and the line under it says where. The usual cases are in `fixtures/notification_cases.json`;
these are the ones it does not list."""

import uuid
from types import SimpleNamespace

from django.test import SimpleTestCase

from origin.models.chat.unified_models import ActivityType, ChannelKind
from origin.services.activity_minimal_card import NoticeLink
from origin.services.notice import _push_spec, under_place
from origin.services.v3_activity import (
    SURFACE_CHAT_NOTE,
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
)


def _mention(*, surface_type=None, meta=None, channel=None):
    return SimpleNamespace(
        activity_type=ActivityType.MENTION,
        actor=SimpleNamespace(username="Aoi"),
        actor_id=uuid.uuid4(),
        recipient_id=uuid.uuid4(),
        surface_type=surface_type,
        meta=meta or {},
        channel=channel,
        message=None,
        message_id=None,
    )


def _chat(kind=ChannelKind.GM, title="Design"):
    return SimpleNamespace(kind=kind, title=title, id=uuid.uuid4())


class MentionWordsTests(SimpleTestCase):
    def test_the_line_under_a_mention_in_a_task_or_a_note(self):
        for surface, meta, line in (
            (SURFACE_PERSONAL_NOTE, {}, "In a note"),
            (SURFACE_CHAT_NOTE, {"noteTitle": "  "}, "In a note"),
            # A project's note that belongs to no task has no task id to show.
            (SURFACE_TASK_NOTE, {"noteTitle": "Login plan"}, "Login plan"),
            (SURFACE_TASK_NOTE, {}, "In a note"),
            (SURFACE_TASK_NOTE, {"displayId": "WEB-7", "noteTitle": "Login plan"}, "WEB-7"),
            (SURFACE_TASK_BODY, {}, "In a task"),
            (SURFACE_TASK_BODY, {"isComment": True}, "In a comment"),
            (SURFACE_PERSONAL_NOTE, {"isComment": True, "noteTitle": 7}, "In a comment"),
        ):
            with self.subTest(surface=surface, meta=meta):
                spec = _push_spec(_mention(surface_type=surface, meta=meta))
                self.assertEqual((spec["title"], spec["body"]), ("Aoi mentioned you", line))

    def test_a_long_note_title_is_one_short_line(self):
        spec = _push_spec(
            _mention(surface_type=SURFACE_PERSONAL_NOTE, meta={"noteTitle": "Ideas\n" + "x" * 300})
        )
        self.assertNotIn("\n", spec["body"])
        self.assertEqual(len(spec["body"]), 140)

    def test_only_a_mention_in_a_chat_puts_the_chats_name_above_its_text(self):
        spec = _push_spec(_mention(channel=_chat()))
        self.assertEqual((spec["place"], spec.get("names_place")), ("Design", True))
        # A direct chat has no name to show.
        direct = _push_spec(_mention(channel=_chat(ChannelKind.DM, "")))
        self.assertEqual(direct["place"], "")
        # An assignment is not a mention: its words stay.
        given = _push_spec(_mention(channel=_chat(), meta={"taskAssign": True}))
        self.assertEqual(given["title"], "Aoi assigned you a task")
        self.assertNotIn("names_place", given)

    def test_someone_who_cannot_open_the_chat_is_not_told_its_name(self):
        link = NoticeLink("/workspace/tasks/project/1/task/2", chat_open=False)
        spec = _push_spec(_mention(channel=_chat(ChannelKind.PM, "Secret")), task_link=link)
        self.assertNotIn("place", spec)

    def test_the_place_is_the_line_above_the_words(self):
        self.assertEqual(under_place("Design", "Look"), "Design\nLook")
        self.assertEqual(under_place("", "Look"), "Look")
        self.assertEqual(under_place("Design", ""), "Design")
