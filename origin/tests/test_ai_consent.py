"""The phone app asks before AI gets a person's data (MIP-3489, `services/ai_consent.py`).

No request here reaches an AI: a refusal comes before the view's own code, and a request that is
let in carries a body the view refuses.
"""

import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APIClient

from origin.models.common.ai_consent_models import AiConsent
from origin.models.common.inbox_models import InboxItems
from origin.models.common.schedule_models import MemberSchedule
from origin.services import ai_consent, app_sessions
from origin.services.account_deletion import delete_account
from origin.services.schedule_jobs import JOBS
from origin.services.session_tokens import SessionRefreshToken
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/ai-consent/"
AI_ROUTES = [
    "/api/v2/agent/ask/",
    "/api/v2/agent/decide/",
    "/api/v2/agent/note-summary/",
    "/api/v2/agent/thread-summary/",
]
ON = {"APP_AI_CONSENT_REQUIRED": "true"}


class AiConsentTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        env = patch.dict(os.environ, ON)
        env.start()
        self.addCleanup(env.stop)
        self.phone = APIClient()
        tokens = app_sessions.start(self.user, client_id="phone")
        self.phone.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens.access}")
        self.web = APIClient()
        access = SessionRefreshToken.for_user(self.user).access_token
        self.web.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def agree(self, agreed=True, version=ai_consent.VERSION):
        return self.phone.put(URL, {"agreed": agreed, "version": version}, format="json")

    def refused(self, client, url) -> bool:
        response = client.post(url, {}, format="json")
        if response.status_code != 403:
            return False
        self.assertEqual(response.json()["code"], ai_consent.CODE, url)
        return True

    def test_the_app_is_refused_until_the_person_says_yes(self):
        for url in AI_ROUTES:
            self.assertTrue(self.refused(self.phone, url), url)
        self.assertEqual(self.agree().status_code, 200)
        for url in AI_ROUTES:
            self.assertFalse(self.refused(self.phone, url), url)

    def test_taking_the_yes_back_refuses_again(self):
        self.agree()
        self.assertEqual(self.agree(False).json()["agreed"], False)
        self.assertTrue(self.refused(self.phone, AI_ROUTES[0]))

    def test_the_web_is_not_asked(self):
        for url in AI_ROUTES:
            self.assertFalse(self.refused(self.web, url), url)
        self.assertEqual(self.web.get(URL).json()["required"], False)

    def test_off_nothing_is_refused(self):
        with patch.dict(os.environ, {"APP_AI_CONSENT_REQUIRED": ""}):
            for url in AI_ROUTES:
                self.assertFalse(self.refused(self.phone, url), url)
            self.assertEqual(self.phone.get(URL).json()["required"], False)

    def test_the_state_says_what_the_app_needs(self):
        self.assertEqual(
            self.phone.get(URL).json(),
            {"required": True, "agreed": False, "version": ai_consent.VERSION},
        )

    def test_a_yes_to_another_wording_does_not_count(self):
        old = self.agree(version="2000-01")
        self.assertEqual((old.status_code, old.json()), (409, {"error": "version_outdated"}))
        self.agree()
        AiConsent.objects.update(version="2000-01")
        self.assertTrue(self.refused(self.phone, AI_ROUTES[0]))

    def test_an_answer_must_be_a_yes_or_a_no(self):
        for value in (None, "true", 1):
            self.assertEqual(self.agree(value).status_code, 400, value)
        self.assertFalse(AiConsent.objects.exists())

    def test_signed_out_nothing_is_answered(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)

    def test_deleting_the_account_removes_the_answer(self):
        person = get_user_model().objects.create_user("lone@example.com", "lone", "pw-123456789!")
        ai_consent.record(person, agreed=True)
        delete_account(person)
        self.assertFalse(AiConsent.objects.exists())

    def test_a_schedule_that_uses_ai_is_not_run_without_a_yes(self):
        job = next(key for key, spec in JOBS.items() if spec.ai_applies({}))
        schedule = MemberSchedule.objects.create(
            user=self.user,
            team=self.team,
            name="ai",
            job=job,
            params={},
            frequency="daily",
            time_of_day="09:00",
        )
        url = f"/api/v2/schedules/{schedule.id}/run/?team_id={self.team.team_id}"
        self.assertTrue(self.refused(self.phone, url))
        self.assertFalse(self.refused(self.web, url))

    def schedule(self, job, **params):
        return MemberSchedule.objects.create(
            user=self.user,
            team=self.team,
            name=job,
            job=job,
            params=params,
            frequency="daily",
            time_of_day="09:00",
            enabled=False,
        )

    def test_changing_a_schedule_is_judged_by_what_it_becomes(self):
        plain = next(key for key, spec in JOBS.items() if not spec.uses_ai)
        ai = next(key for key, spec in JOBS.items() if spec.ai_applies({}))
        opt_in = next(k for k, s in JOBS.items() if s.uses_ai and not s.ai_applies({}))
        team = f"?team_id={self.team.team_id}"
        cases = [
            (self.schedule(plain), {"job": ai}, True),
            (self.schedule(opt_in), {"params": {"ai_sentences": True}}, True),
            (self.schedule(plain), {"job": opt_in, "params": {"ai_sentences": True}}, True),
            (self.schedule(opt_in, ai_sentences=True), {"params": {}}, False),
            (self.schedule(plain), {"name": "renamed"}, False),
        ]
        for row, change, asks in cases:
            with self.subTest(job=row.job, change=change):
                url = f"/api/v2/schedules/{row.id}/{team}"
                response = self.phone.patch(url, change, format="json")
                got = response.status_code == 403 and response.json().get("code")
                self.assertEqual(got == ai_consent.CODE, asks, response.content)

    def test_turning_an_ai_report_back_on_from_the_inbox(self):
        ai = next(key for key, spec in JOBS.items() if spec.ai_applies({}))
        plain = next(key for key, spec in JOBS.items() if not spec.uses_ai)
        for job, asks in ((ai, True), (plain, False)):
            row = self.schedule(job)
            item = InboxItems.objects.create(
                sender=self.user,
                receiver=self.user,
                item_type=10,
                item_body={},
                item_optionals={"schedule_id": str(row.id)},
            )
            url = f"/api/v2/inbox/{item.item_id}/ai/"
            with self.subTest(job=job):
                response = self.phone.post(f"{url}on/", {}, format="json")
                got = response.status_code == 403 and response.json().get("code")
                self.assertEqual(got == ai_consent.CODE, asks, response.content)
                # Turning it off needs no yes.
                off = self.phone.post(f"{url}off/", {}, format="json")
                self.assertEqual(off.status_code, 200, off.content)

    def test_search_goes_by_the_words_alone_without_a_yes(self):
        body = {"query": "kiosk", "team_id": str(self.team.team_id)}
        with patch("origin.search_engine.views.search", return_value={"results": []}) as search:

            def vector(client) -> bool:
                response = client.post("/api/v2/search/", body, format="json")
                self.assertEqual(response.status_code, 200, response.content)
                return search.call_args.kwargs["use_vector"]

            self.assertFalse(vector(self.phone))
            self.assertTrue(vector(self.web))
            self.agree()
            self.assertTrue(vector(self.phone))

    def test_a_no_also_stops_the_ai_that_runs_by_itself(self):
        ai = next(key for key, spec in JOBS.items() if spec.ai_applies({}))
        opt_in = next(k for k, s in JOBS.items() if s.uses_ai and not s.ai_applies({}))
        plain = next(key for key, spec in JOBS.items() if not spec.uses_ai)
        rows = [
            self.schedule(ai),
            self.schedule(opt_in, ai_sentences=True),
            self.schedule(plain),
        ]
        MemberSchedule.objects.filter(user=self.user).update(enabled=True)

        ai_consent.record(self.user, agreed=False)

        only_ai, with_sentences, without_ai = (
            MemberSchedule.objects.get(pk=row.pk) for row in rows
        )
        self.assertFalse(only_ai.enabled)
        self.assertTrue(with_sentences.enabled)
        self.assertIs(with_sentences.params["ai_sentences"], False)
        self.assertTrue(without_ai.enabled)
