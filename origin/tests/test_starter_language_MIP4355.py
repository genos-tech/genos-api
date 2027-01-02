"""MIP-4355: a new person's starter content is in one language, theirs."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase
from rest_framework.test import APIClient

from origin.models.common.team_models import TeamMaster
from origin.models.project.prj_models import ProjectMaster
from origin.services.organisation_examples import COPY
from origin.services.starter_language import starter_language
from origin.services.starter_seeder import JAPANESE_STARTER_BLUEPRINT, STARTER_BLUEPRINT
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


class StarterLanguageMIP4355(SimpleTestCase):
    def _of(self, account=None, browser="", asked=None):
        request = RequestFactory().get("/", HTTP_ACCEPT_LANGUAGE=browser)
        return starter_language(User(language=account), request, asked)

    def test_japanese_for_japanese_and_english_for_everyone_else(self):
        for asked, account, browser, expected in (
            ("ja", "en", "en", "ja"),
            ("ja-JP", None, "", "ja"),
            ("en", "ja", "ja", "en"),
            ("zh", "ja", "ja", "en"),
            (None, "ja", "en-US", "ja"),
            ("", "fr", "ja", "en"),
            (None, None, "ja,en-US;q=0.9", "ja"),
            (None, None, "en-US,ja;q=0.9", "en"),
            (None, None, "de", "en"),
            (None, None, "", "en"),
            (7, None, "ja", "ja"),
        ):
            with self.subTest(asked=asked, account=account, browser=browser):
                self.assertEqual(self._of(account, browser, asked), expected)


class FirstWorkspaceLanguageMIP4355(BaseAPITestCase):
    def _start(self, **body):
        user = User.objects.create_user(
            username="newja", email="newja@example.com", password="testpass123"
        )
        client = APIClient()
        client.force_authenticate(user=user)
        with mock.patch("origin.services.starter_seeder.kick_off_demo_reindex"):
            answer = client.post(
                "/api/v2/team/start/",
                {"team_name": "W", "with_starter": True, **body},
                format="json",
            )
        self.assertEqual(answer.status_code, 201, answer.data)
        team = TeamMaster.objects.get(team_id=answer.data["teamDetails"]["teamId"])
        return set(ProjectMaster.objects.filter(team=team).values_list("project_name", flat=True))

    def test_the_language_the_app_sends_is_used_for_everything(self):
        self.assertEqual(
            self._start(language="ja"),
            {
                JAPANESE_STARTER_BLUEPRINT["name"],
                COPY["ja"]["project"],
                COPY["ja"]["private_project"],
            },
        )

    def test_an_app_that_sends_none_gets_english_without_a_japanese_browser(self):
        self.assertEqual(
            self._start(),
            {STARTER_BLUEPRINT["name"], COPY["en"]["project"], COPY["en"]["private_project"]},
        )
