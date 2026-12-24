"""Each switch of Settings > Notifications > Mentions covers one kind of mention, on both away
channels (MIP-3668).

The names live in two repositories: the web app stores a switch under its own key and this API
reads it. `PAGE_PUSH_SWITCHES` is the list of genos-frontend `categories.ts` (the `mentions`
group), and `PAGE_EMAIL_SWITCHES` that of `emailCategories.ts` (stored as `email:<key>`). The web
app's `mentionSwitchNames.test.ts` holds the same names. Change both together.
"""

import uuid
from types import SimpleNamespace
from unittest import mock

from origin.models.chat.unified_models import ActivityType, ChannelKind
from origin.models.common.notification_models import (
    NotificationPreference,
    PushSubscription,
)
from origin.services import webpush_dispatch, webpush_gating
from origin.services.email_enqueue import _email_spec
from origin.services.email_gating import should_email
from origin.services.v3_activity import (
    SURFACE_CHAT_NOTE,
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
)
from origin.services.webpush_gating import should_push
from origin.tests.test_base import BaseAPITestCase

# The page's key -> the category the push of that kind is grouped and tagged as.
PAGE_PUSH_SWITCHES = {
    "mention_chat": "mention_chat",
    "mention_thread": "mention_chat",
    "mention_task_body": "mention_task",
    "mention_task_comment": "mention_chat",
    "mention_note_my": "mention_note",
    "mention_note_task": "mention_task",
    "mention_note_chat": "mention_note",
}

# The page's push key -> the email panel's key that covers the same kind.
PAGE_EMAIL_SWITCHES = {
    "mention_chat": "mention_chat",
    "mention_thread": "mention_thread",
    "mention_task_body": "mention_task",
    "mention_task_comment": "mention_task",
    "mention_note_my": "mention_note",
    "mention_note_task": "mention_note",
    "mention_note_chat": "mention_note",
}

_SURFACES = {
    "mention_task_body": SURFACE_TASK_BODY,
    "mention_note_my": SURFACE_PERSONAL_NOTE,
    "mention_note_task": SURFACE_TASK_NOTE,
    "mention_note_chat": SURFACE_CHAT_NOTE,
}


class MentionSwitchTestBase(BaseAPITestCase):
    def _act(self, kind, **meta):
        """A mention of `user2` of the given kind, as the push and the email read it."""
        surface = _SURFACES.get(kind)
        fields = {
            "id": uuid.uuid4(),
            "recipient_id": self.user2.id,
            "actor": self.user,
            "actor_id": self.user.id,
            "activity_type": ActivityType.MENTION,
            "surface_type": surface,
            "team_id": self.team.team_id,
            "meta": dict(meta),
            "channel": None,
            "message": None,
            "message_id": None,
        }
        if surface is None:
            fields["channel"] = SimpleNamespace(id=uuid.uuid4(), kind=ChannelKind.PM)
            fields["message_id"] = uuid.uuid4()
            fields["message"] = SimpleNamespace(
                body_text="hello",
                is_thread_reply=kind in ("mention_thread", "mention_task_comment"),
                metadata={"taskCommentId": 7} if kind == "mention_task_comment" else {},
                task_id=None,
                thread_root_id=None,
                parent_id=None,
                sender=self.user,
            )
        return SimpleNamespace(**fields)

    def _store(self, **category_settings):
        NotificationPreference.objects.update_or_create(
            user=self.user2, defaults={"category_settings": category_settings}
        )


class MentionPushSwitchTests(MentionSwitchTestBase):
    def setUp(self):
        super().setUp()
        PushSubscription.objects.create(
            user=self.user2, endpoint="https://push.example/a", p256dh="p", auth="a"
        )

    def _pushed(self):
        """The kinds that are pushed when each kind of mention happens once."""
        sent = set()
        with (
            mock.patch.object(webpush_dispatch, "vapid_configured", return_value=True),
            mock.patch.object(webpush_dispatch._executor, "submit") as submit,
        ):
            for kind in PAGE_PUSH_SWITCHES:
                submit.reset_mock()
                webpush_dispatch.dispatch_push_for_activities([self._act(kind)])
                if submit.called:
                    sent.add(kind)
        return sent

    def test_the_names_are_the_pages(self):
        self.assertEqual(webpush_gating.MENTION_SWITCHES, set(PAGE_PUSH_SWITCHES))

    def test_each_kind_names_its_switch_and_keeps_its_category(self):
        for kind, category in PAGE_PUSH_SWITCHES.items():
            spec = webpush_dispatch._push_spec(self._act(kind))
            self.assertEqual((spec["switch"], spec["category"]), (kind, category), kind)

    def test_everything_is_pushed_by_default(self):
        self.assertEqual(self._pushed(), set(PAGE_PUSH_SWITCHES))

    def test_one_switch_off_stops_exactly_its_kind(self):
        for off in PAGE_PUSH_SWITCHES:
            self._store(**{off: False})
            self.assertEqual(self._pushed(), set(PAGE_PUSH_SWITCHES) - {off}, off)

    def test_an_assignment_follows_the_chat_switch(self):
        self._store(mention_chat=False)
        act = self._act("mention_chat", taskAssign=True)
        self.assertEqual(webpush_dispatch._push_spec(act)["switch"], "mention_chat")

    def test_a_coarse_name_covers_its_kinds_until_the_page_says_otherwise(self):
        self._store(mention_task=False)
        self.assertEqual(
            self._pushed(), set(PAGE_PUSH_SWITCHES) - {"mention_task_body", "mention_note_task"}
        )
        self._store(mention_task=False, mention_task_body=True)
        self.assertEqual(self._pushed(), set(PAGE_PUSH_SWITCHES) - {"mention_note_task"})

    def test_a_push_that_is_not_a_mention_reads_its_category(self):
        self._store(reactions=False)
        self.assertFalse(should_push(self.user2.id, "reactions"))


class MentionEmailSwitchTests(MentionSwitchTestBase):
    def test_each_kind_is_filed_under_its_email_switch(self):
        for kind, category in PAGE_EMAIL_SWITCHES.items():
            self.assertEqual(_email_spec(self._act(kind))["category"], category, kind)

    def test_one_email_switch_off_stops_exactly_its_kinds(self):
        for off in set(PAGE_EMAIL_SWITCHES.values()):
            self._store(**{f"email:{off}": False})
            stopped = {
                kind
                for kind in PAGE_EMAIL_SWITCHES
                if not should_email(self.user2.id, _email_spec(self._act(kind))["category"])
            }
            self.assertEqual(stopped, {k for k, v in PAGE_EMAIL_SWITCHES.items() if v == off}, off)
