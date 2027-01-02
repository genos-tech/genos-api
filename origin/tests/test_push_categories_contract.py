"""One event, one card (MIP-3654): the pushes this API sends and the cards the web page raises
have to fit together, and they live in two repositories.

The page waits for the push of an event before it raises a card of its own, so it must know every
category that is pushed. `PUSHED` is the same list as in genos-frontend
(`src/__tests__/pushCategoriesMIP3654.test.ts`). A new category here: add it to both.
"""

from unittest.mock import patch

from django.test import SimpleTestCase

from origin.services import ai_app_switches, webpush_dispatch, webpush_gating

PUSHED = {
    "agent_run_done",
    "ai_app",
    "ai_app_app_connected",
    "ai_app_comment_deleted",
    "ai_app_milestone_created",
    "ai_app_milestone_deleted",
    "ai_app_milestone_status",
    "ai_app_note_commented",
    "ai_app_note_created",
    "ai_app_note_deleted",
    "ai_app_note_edited",
    "ai_app_note_sharing",
    "ai_app_project_members",
    "ai_app_refusal_burst",
    "ai_app_task_commented",
    "ai_app_task_created",
    "ai_app_task_deleted",
    "ai_app_task_status",
    "ai_app_todo_created",
    "ai_app_todo_deleted",
    "chats",
    "comments",
    "huddle_ring",
    "huddle_start",
    "inbox",
    "mention_chat",
    "mention_note",
    "mention_task",
    "mention_thread",
    "message_reminder",
    "reactions",
    "task_closed",
    "task_comments",
    "task_reminder",
    "thread_replies",
    "todo_reminder",
}


# Pushed, but with no switch of that name in the web app. Each says why (MIP-4120).
NO_SWITCH = {
    "mention_task": "coarse name: `MENTION_SWITCHES` has one switch for each kind of place",
    "mention_note": "coarse name: `MENTION_SWITCHES` has one switch for each kind of place",
    "ai_app": "a change of 10 or more items: the switch of its group (`enable_ai_apps`)",
}
# The switch is that of the group: the web app shows no row for the category itself.
GROUP_SWITCH = {"chats", "thread_replies", "task_comments", "comments"}
# A row of its own in Settings > Notifications, or in Settings > Huddles.
OWN_SWITCH = {
    "agent_run_done",
    "huddle_ring",
    "huddle_start",
    "inbox",
    "mention_chat",
    "mention_thread",
    "message_reminder",
    "reactions",
    "task_closed",
    "task_reminder",
    "todo_reminder",
    *ai_app_switches.KEYS,
}


class PushCategoriesContractTests(SimpleTestCase):
    def test_every_push_has_a_switch_or_a_written_reason(self):
        groups = [OWN_SWITCH, GROUP_SWITCH, set(NO_SWITCH)]
        self.assertEqual(set(webpush_gating._PUSH_DEFAULTS), set().union(*groups))
        self.assertEqual(sum(map(len, groups)), len(set().union(*groups)), "listed twice")
        self.assertTrue(all(NO_SWITCH.values()))
        for category in GROUP_SWITCH:
            self.assertIn(category, webpush_gating._COARSE_FIELD)

    def test_the_page_knows_every_category_that_is_pushed(self):
        self.assertEqual(set(webpush_gating._PUSH_DEFAULTS), PUSHED)

    def test_no_card_is_asked_to_stay_until_it_is_dismissed(self):
        """Every card goes away by itself, a push's like a page's. The one that stays is a ringing
        huddle's, which asks for it itself (`test_huddle_notices`)."""
        sub = {"id": 1, "endpoint": "e", "p256dh": "p", "auth": "a", "device_id": "d"}
        with (
            patch.object(webpush_dispatch, "should_push", return_value=True),
            patch.object(webpush_dispatch, "PushSubscription") as subscriptions,
            patch.object(webpush_dispatch.presence, "is_device_visible", return_value=False),
            patch.object(webpush_dispatch, "unread_badge_total", return_value=None),
            patch.object(webpush_dispatch._executor, "submit") as submit,
        ):
            subscriptions.objects.filter.return_value.values.return_value = [sub]
            for category in sorted(PUSHED):
                sent = webpush_dispatch._queue_push(
                    recipient_id="u", category=category, title="t", body="", url="/", tag="x:1"
                )
                self.assertTrue(sent, category)
        self.assertEqual(submit.call_count, len(PUSHED))
        for call in submit.call_args_list:
            self.assertFalse(call.kwargs["payload"].get("requireInteraction", False))
