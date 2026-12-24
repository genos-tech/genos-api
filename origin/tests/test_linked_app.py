"""The Mac app and a browser on one computer show one card (MIP-3655)."""

import time
from unittest.mock import patch

from django.core.cache import cache

from origin.models.common.notification_models import NotificationPreference, PushSubscription
from origin.models.common.user_models import CustomUser
from origin.services import linked_app, presence, webpush_dispatch
from origin.tests.test_base import BaseAPITestCase

LINK = "/api/v2/user/app-link/"
APP = "/api/v2/user/presence/app/"
CHROME, MAC_APP, PHONE = "browser-1", "app-1", "phone-1"


class LinkedAppBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.authenticate(self.user)

    def _link(self, browser=CHROME, app=MAC_APP):
        asked = self.client.post(LINK, {"device_id": browser, "side": "browser"}, format="json")
        self.assertEqual(asked.status_code, 202)
        return self._answer(asked.data["code"], app)

    def _answer(self, code, app=MAC_APP):
        body = {"device_id": app, "side": "app", "code": code}
        return self.client.post(LINK, body, format="json").data

    def _runs(self, app=MAC_APP):
        return self.client.post(APP, {"device_id": app}, format="json").data["linked"]

    def _linked(self, device):
        return self.client.get(LINK, {"device_id": device}).data["linked"]

    def _quiet(self, device, **more):
        return self.client.get(APP, {"device_id": device, **more}).data["quiet"]

    def _push(self, category="reactions", handed=True, answers=(MAC_APP,), **more):
        """(endpoints pushed to, the cards handed to the app). `answers`: the apps that say that
        the card came."""
        sent, cards = [], []

        def send_app_card(user_id, card):
            card_id = card.pop("id")
            cards.append(card)
            for app in answers:
                self.client.post(APP, {"device_id": app, "card": card_id}, format="json")
            return handed

        with (
            patch.object(linked_app, "ANSWER_SECONDS", 0),
            patch.object(webpush_dispatch, "should_push", return_value=True),
            patch.object(webpush_dispatch, "unread_badge_total", return_value=None),
            patch.object(
                webpush_dispatch,
                "send_web_push",
                side_effect=lambda **k: sent.append(k["endpoint"]),
            ),
            patch.object(webpush_dispatch._executor, "submit", side_effect=lambda fn, **k: fn(**k)),
            patch.object(linked_app.realtime_push, "send_app_card", side_effect=send_app_card),
        ):
            webpush_dispatch._queue_push(
                recipient_id=self.user.id,
                category=category,
                title="Bo reacted",
                body="",
                url="/workspace/x",
                tag=f"{category}:1",
                **more,
            )
        return sorted(e.rsplit("/", 1)[1] for e in sent), cards


class LinkTests(LinkedAppBase):
    def test_the_browser_asks_and_the_app_answers(self):
        self.assertEqual(self._link(), {"linked": True})
        self.assertTrue(self._linked(CHROME))
        self.assertTrue(self._linked(MAC_APP))
        self.assertFalse(self._linked(PHONE))

    def _ask(self, browser=CHROME):
        body = {"device_id": browser, "side": "browser"}
        return self.client.post(LINK, body, format="json").data["code"]

    def test_the_app_needs_the_code_the_browser_got_and_only_once(self):
        for code in ("", "wrong", None):
            self.assertFalse(self._answer(code)["linked"])
        code = self._ask()
        self.assertTrue(self._answer(code)["linked"])
        # The same address opened again changes nothing.
        self.assertFalse(self._answer(code, "app-2")["linked"])

    def test_two_computers_at_once_are_not_mixed_up(self):
        first, second = self._ask("browser-1"), self._ask("browser-2")
        self.assertTrue(self._answer(first, "app-1")["linked"])
        self.assertTrue(self._answer(second, "app-2")["linked"])
        self.user.refresh_from_db()
        self.assertEqual(
            linked_app.links_of(self.user), {"browser-1": "app-1", "browser-2": "app-2"}
        )

    def test_somebody_elses_app_cannot_answer(self):
        code = self._ask()
        self.authenticate(self.user2)
        self.assertFalse(self._answer(code)["linked"])

    def test_a_setting_saved_from_an_older_copy_keeps_the_link(self):
        stale = CustomUser.objects.get(pk=self.user.pk)
        self._link()
        self.client.force_authenticate(user=stale)
        self.client.patch("/api/v2/user/preferences/ui-settings/", {"theme": "dark"}, format="json")
        self.user.refresh_from_db()
        self.assertEqual(self.user.ui_settings["theme"], "dark")
        self.assertEqual(linked_app.links_of(self.user), {CHROME: MAC_APP})

    def test_either_side_undoes_it_and_other_settings_stay(self):
        for side in (CHROME, MAC_APP):
            with self.subTest(side):
                self.user.ui_settings = {"theme": "dark"}
                self.user.save()
                self._link()
                self._runs()
                self.assertEqual(
                    self.client.delete(LINK, {"device_id": side}, format="json").status_code, 204
                )
                self.user.refresh_from_db()
                self.assertEqual(self.user.ui_settings, {"theme": "dark"})
                self.assertFalse(self._quiet(CHROME))
                self.assertFalse(self._runs())

    def test_the_number_of_links_is_limited(self):
        for n in range(linked_app.MAX_LINKS + 3):
            self._link(browser=f"browser-{n}", app="old-app" if n < 5 else MAC_APP)
        self.user.refresh_from_db()
        links = linked_app.links_of(self.user)
        self.assertEqual(len(links), linked_app.MAX_LINKS)
        self.assertEqual(sum(1 for app in links.values() if app == MAC_APP), 8)

    def test_a_setting_that_is_not_a_link_is_ignored(self):
        self.user.ui_settings = {linked_app.SETTING: {"b": 1, "": "a", "x" * 65: "a", "ok": "a"}}
        self.assertEqual(linked_app.links_of(self.user), {"ok": "a"})
        self.user.ui_settings = {linked_app.SETTING: "nonsense"}
        self.assertEqual(linked_app.links_of(self.user), {})

    def test_a_missing_id_is_refused(self):
        for body in ({"side": "app"}, {"device_id": "x"}, {"device_id": "x" * 65, "side": "app"}):
            self.assertEqual(self.client.post(LINK, body, format="json").status_code, 400)
        self.assertEqual(self.client.post(APP, {}, format="json").status_code, 400)
        self.assertFalse(self._quiet(""))

    def test_the_setting_is_offered_only_to_people_who_have_the_app(self):
        self.assertFalse(self.client.get(LINK, {"device_id": CHROME}).data["appSeen"])
        self.assertFalse(self._runs())
        self.assertTrue(self.client.get(LINK, {"device_id": CHROME}).data["appSeen"])


class WhoShowsTheCardTests(LinkedAppBase):
    def test_the_browser_is_quiet_only_while_the_app_runs(self):
        self._link()
        self.assertFalse(self._quiet(CHROME))
        self.assertTrue(self._runs())
        self.assertTrue(self._quiet(CHROME))
        self.assertFalse(self._quiet(PHONE))
        self.client.delete(APP, {"device_id": MAC_APP}, format="json")
        self.assertFalse(self._quiet(CHROME))

    def test_the_app_is_quiet_only_while_the_person_works_in_the_linked_browser(self):
        self._link()
        self.assertFalse(self._quiet(MAC_APP))
        presence.mark_visible(self.user.id, PHONE)
        self.assertFalse(self._quiet(MAC_APP))
        presence.mark_visible(self.user.id, CHROME)
        self.assertTrue(self._quiet(MAC_APP))

    def test_a_browser_that_was_just_left_shows_it_unless_the_person_went_to_the_app(self):
        self._link()
        self._runs()
        self.assertFalse(self._quiet(CHROME, just_left="1"))
        presence.mark_visible(self.user.id, MAC_APP)
        self.assertTrue(self._quiet(CHROME, just_left="1"))

    def test_an_ai_answer_only_the_browser_knows_is_asked_by_its_tag(self):
        self._link()
        self._runs()
        self.assertFalse(self._quiet(CHROME, tag="agent_run_done:r1"))
        with (
            patch.object(linked_app.realtime_push, "send_app_card", return_value=True),
            patch.object(linked_app.cache, "delete_many"),
            patch.object(linked_app, "ANSWER_SECONDS", 0),
        ):
            linked_app.hand_to_app(self.user.id, {"tag": "agent_run_done:r1"}, {CHROME: MAC_APP})
        self.assertTrue(self._quiet(CHROME, tag="agent_run_done:r1"))
        # Handed to the app of another computer only: this browser's own is not running.
        self.client.delete(APP, {"device_id": MAC_APP}, format="json")
        self.assertFalse(self._quiet(CHROME, tag="agent_run_done:r1"))

    def test_the_browser_is_told_whether_the_app_it_is_linked_to_runs(self):
        self._link()
        state = lambda: self.client.get(LINK, {"device_id": CHROME}).data  # noqa: E731
        self.assertEqual((state()["linked"], state()["running"]), (True, False))
        self._runs()
        self.assertTrue(state()["running"])
        # Linked again, to an app that has not said yet that it runs.
        self._link(app="new-id")
        self.assertEqual((state()["linked"], state()["running"]), (True, False))


class PushTests(LinkedAppBase):
    def setUp(self):
        super().setUp()
        for device in (CHROME, PHONE):
            PushSubscription.objects.create(
                user=self.user,
                endpoint=f"https://p/{device}",
                p256dh="p",
                auth="a",
                device_id=device,
            )
        self._link()

    def test_both_get_it_while_the_app_is_not_running(self):
        self.assertEqual(self._push(), ([CHROME, PHONE], []))

    def test_the_app_gets_the_card_of_the_browser_and_the_phone_keeps_its_own(self):
        self._runs()
        sent, cards = self._push()
        self.assertEqual(sent, [PHONE])
        self.assertEqual(
            cards,
            [
                {
                    "apps": [MAC_APP],
                    "tag": "reactions:1",
                    "title": "Bo reacted",
                    "body": "",
                    "url": "/workspace/x",
                    "icon": None,
                    "messageId": None,
                }
            ],
        )

    def test_the_app_is_told_which_message_a_card_is_about(self):
        self._runs()
        _, [card] = self._push("chats", message_id=7)
        self.assertEqual(card["messageId"], "7")

    def test_an_app_that_does_not_answer_loses_nothing(self):
        self._runs()
        sent, cards = self._push(answers=())
        self.assertEqual((sent, len(cards)), ([CHROME, PHONE], 1))
        # Nor does the next card wait for it.
        self.assertFalse(self._quiet(CHROME))
        self.assertEqual(self._push(), ([CHROME, PHONE], []))
        self._runs()
        self.assertEqual(self._push()[0], [PHONE])

    def test_only_the_browser_of_the_silent_app_gets_its_push(self):
        PushSubscription.objects.create(
            user=self.user,
            endpoint="https://p/browser-2",
            p256dh="p",
            auth="a",
            device_id="browser-2",
        )
        self._link("browser-2", "app-2")
        self._runs()
        self._runs("app-2")
        self.assertEqual(self._push()[0], ["browser-2", PHONE])

    def test_a_report_that_crossed_an_undo_holds_nothing_back(self):
        self._runs()
        self.client.delete(LINK, {"device_id": CHROME}, format="json")
        cache.set(linked_app._running_key(self.user.id, CHROME), MAC_APP)
        # The app, linked to nothing now, has the card by itself (`OwnCardTests`).
        self.assertEqual(self._push("chats"), ([CHROME, PHONE], []))
        self.assertEqual(self._push()[0], [CHROME, PHONE])

    def test_the_browser_gets_the_push_when_the_app_cannot_be_told(self):
        self._runs()
        sent, _ = self._push(handed=False)
        self.assertEqual(sent, [CHROME, PHONE])
        self.assertFalse(self._quiet(CHROME, tag="reactions:1"))

    def test_a_browser_in_use_is_not_answered_for_by_the_app(self):
        self._runs()
        presence.mark_visible(self.user.id, CHROME)
        self.assertEqual(self._push(), ([PHONE], []))
        # A reminder goes to a browser in use as well: its page shows it.
        self.assertEqual(
            self._push("todo_reminder", presence_scope="ignore"), ([CHROME, PHONE], [])
        )

    def test_another_persons_running_app_changes_nothing(self):
        self._runs()
        self.authenticate(self.user2)
        self._runs()
        self.assertEqual(linked_app.browsers_with_app(self.user2.id, [CHROME]), {})

    def test_without_a_link_a_push_costs_no_more_queries(self):
        self._push()
        with self.assertNumQueries(1):
            self._push()


class OwnCardTests(LinkedAppBase):
    """A running app gets the cards its page does not raise by itself (MIP-3666), with or without
    a linked browser."""

    def _subscribe(self, device):
        PushSubscription.objects.create(
            user=self.user,
            endpoint=f"https://p/{device}",
            p256dh="p",
            auth="a",
            device_id=device,
        )

    def test_the_app_gets_what_its_page_does_not_raise_itself(self):
        self.assertFalse(self._runs())
        for category in ("reactions", "inbox", "agent_run_done"):
            with self.subTest(category):
                self.assertEqual(
                    self._push(category),
                    (
                        [],
                        [
                            {
                                "apps": [MAC_APP],
                                "tag": f"{category}:1",
                                "title": "Bo reacted",
                                "body": "",
                                "url": "/workspace/x",
                                "icon": None,
                                "messageId": None,
                            }
                        ],
                    ),
                )

    def test_what_the_page_raises_itself_is_left_to_it(self):
        self._runs()
        for category in (
            "chats",
            "thread_replies",
            "mention_chat",
            "mention_task",
            "task_comments",
            "task_closed",
            "ai_app",
            "message_reminder",
            "todo_reminder",
            "task_reminder",
        ):
            with self.subTest(category):
                self.assertEqual(self._push(category), ([], []))

    def test_an_app_that_does_not_run_gets_nothing(self):
        self.assertEqual(self._push(), ([], []))
        self._runs()
        self.client.delete(APP, {"device_id": MAC_APP}, format="json")
        self.assertEqual(self._push(), ([], []))

    def test_an_app_that_stopped_saying_so_is_forgotten(self):
        self._runs()
        later = time.time() + linked_app.RUNNING_TTL_SECONDS + 1
        with patch.object(linked_app.time, "time", return_value=later):
            self.assertEqual(self._push(), ([], []))

    def test_every_running_app_gets_the_one_card(self):
        self._runs()
        self._runs("app-2")
        _, [card] = self._push()
        self.assertEqual(card["apps"], [MAC_APP, "app-2"])

    def test_the_app_in_use_shows_it_inside_genos(self):
        self._runs()
        self._runs("app-2")
        presence.mark_visible(self.user.id, MAC_APP)
        _, [card] = self._push()
        self.assertEqual(card["apps"], ["app-2"])
        # An AI answer the person asked for is on the screen they are looking at.
        self.assertEqual(self._push("agent_run_done", presence_scope="user"), ([], []))

    def test_the_browsers_keep_their_push(self):
        self._subscribe(PHONE)
        self._runs()
        sent, cards = self._push()
        self.assertEqual((sent, len(cards)), ([PHONE], 1))

    def test_a_linked_app_gets_the_card_once(self):
        for device in (CHROME, PHONE):
            self._subscribe(device)
        self._link()
        self._runs()
        sent, cards = self._push()
        self.assertEqual((sent, [card["apps"] for card in cards]), ([PHONE], [[MAC_APP]]))
        # A second computer has the app and no linked browser.
        self._runs("app-2")
        sent, cards = self._push()
        self.assertEqual(sent, [PHONE])
        self.assertEqual(sorted(card["apps"] for card in cards), [[MAC_APP], ["app-2"]])

    def test_a_linked_browser_that_gets_no_push_leaves_the_app_its_card(self):
        self._link()
        self._runs()
        self.assertEqual([card["apps"] for card in self._push()[1]], [[MAC_APP]])

    def test_the_browser_page_is_told_that_its_ai_answer_went_to_the_app(self):
        self._link()
        self._runs()
        self.assertFalse(self._quiet(CHROME, tag="agent_run_done:1"))
        self._push("agent_run_done")
        self.assertTrue(self._quiet(CHROME, tag="agent_run_done:1"))

    def test_a_card_that_could_not_be_sent_leaves_the_browser_page_to_show_it(self):
        self._link()
        self._runs()
        self._push("agent_run_done", handed=False, answers=())
        self.assertFalse(self._quiet(CHROME, tag="agent_run_done:1"))

    def test_a_switch_that_is_off_keeps_the_app_silent(self):
        self._runs()
        NotificationPreference.objects.create(
            user=self.user, category_settings={"reactions": False}
        )
        with patch.object(linked_app.realtime_push, "send_app_card") as send:
            sent = webpush_dispatch._queue_push(
                recipient_id=self.user.id,
                category="reactions",
                title="t",
                body="",
                url="/workspace/x",
                tag="reactions:1",
            )
        self.assertFalse(sent)
        send.assert_not_called()

    def test_a_linked_app_stays_quiet_while_its_browser_is_in_use(self):
        self._link()
        self._runs()
        self._runs("app-2")
        presence.mark_visible(self.user.id, CHROME)
        self.assertEqual([card["apps"] for card in self._push()[1]], [["app-2"]])

    def test_a_linked_app_that_did_not_answer_is_not_handed_the_next_card(self):
        self._subscribe(CHROME)
        self._link()
        self._runs()
        self.assertEqual(self._push(answers=())[0], [CHROME])
        self.assertEqual(self._push(), ([CHROME], []))

    def test_another_persons_app_gets_nothing(self):
        self.authenticate(self.user2)
        self._runs("app-2")
        self.assertEqual(self._push(), ([], []))
