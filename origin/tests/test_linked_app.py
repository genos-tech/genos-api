"""The Mac app and a browser on one computer show one card (MIP-3655)."""

from unittest.mock import patch

from django.core.cache import cache

from origin.models.common.notification_models import PushSubscription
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
        return self.client.post(LINK, {"device_id": app, "side": "app"}, format="json").data

    def _runs(self, app=MAC_APP):
        return self.client.post(APP, {"device_id": app}, format="json").data["linked"]

    def _linked(self, device):
        return self.client.get(LINK, {"device_id": device}).data["linked"]

    def _quiet(self, device, **more):
        return self.client.get(APP, {"device_id": device, **more}).data["quiet"]


class LinkTests(LinkedAppBase):
    def test_the_browser_asks_and_the_app_answers(self):
        self.assertEqual(self._link(), {"linked": True})
        self.assertTrue(self._linked(CHROME))
        self.assertTrue(self._linked(MAC_APP))
        self.assertFalse(self._linked(PHONE))

    def test_opening_the_app_without_the_browser_asking_links_nothing(self):
        self.assertFalse(
            self.client.post(LINK, {"device_id": MAC_APP, "side": "app"}, format="json").data[
                "linked"
            ]
        )
        self._link()
        # The request is used up: the same address opened again changes nothing.
        again = self.client.post(LINK, {"device_id": "app-2", "side": "app"}, format="json")
        self.assertFalse(again.data["linked"])

    def test_somebody_elses_app_cannot_answer(self):
        self.client.post(LINK, {"device_id": CHROME, "side": "browser"}, format="json")
        self.authenticate(self.user2)
        answered = self.client.post(LINK, {"device_id": MAC_APP, "side": "app"}, format="json")
        self.assertFalse(answered.data["linked"])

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

    def test_an_ai_answer_only_the_browser_knows_is_asked_by_its_tag(self):
        self._link()
        self._runs()
        self.assertFalse(self._quiet(CHROME, tag="agent_run_done:r1"))
        with patch.object(linked_app.realtime_push, "send_app_card", return_value=True):
            linked_app.hand_to_app(
                self.user.id, "agent_run_done", {"tag": "agent_run_done:r1"}, [MAC_APP]
            )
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
        self.client.post(LINK, {"device_id": CHROME, "side": "browser"}, format="json")
        self.client.post(LINK, {"device_id": "new-id", "side": "app"}, format="json")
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

    def _push(self, category="reactions", handed=True, **more):
        """(endpoints pushed to, the cards handed to the app)"""
        sent, cards = [], []

        def send_app_card(user_id, card):
            cards.append(card)
            return handed

        with (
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
                }
            ],
        )

    def test_what_the_app_hears_live_is_not_handed_over_too(self):
        self._runs()
        for category in sorted(linked_app.HEARD_LIVE):
            self.assertEqual(self._push(category), ([PHONE], []), category)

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
