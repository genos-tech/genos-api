"""The server says nothing about buying to the phone app (MIP-3489, `services/app_words.py`)."""

import json

from django.test import SimpleTestCase
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework_simplejwt.tokens import AccessToken

from origin.search_engine.agent.controller import CREDITS_EXHAUSTED_MESSAGE
from origin.search_engine.agent.tools.base import ToolError
from origin.search_engine.agent_views import _stream_ndjson
from origin.services import app_words
from origin.services.schedules import PLAN_SENTENCE
from origin.services.session_auth import APP_GENERATION_CLAIM
from origin.views.common.base_auth_api_view import AuthenticatedAPIView

# A sentence the server writes, and what the app gets of it.
CASES = [
    (
        "You've created all 50 tasks for this month. Upgrade your plan to keep going.",
        "You've created all 50 tasks for this month.",
    ),
    (
        "You've used all 5 High-effort asks for today. Switch to a lower effort or upgrade your "
        "plan to keep going.",
        "You've used all 5 High-effort asks for today. Switch to a lower effort.",
    ),
    (
        "You've used your 500 AI credits for this month, and any credits you'd bought. The monthly "
        "ones reset on the 1st — or buy more credits, or upgrade your plan, to keep going.",
        "You've used your 500 AI credits for this month, and any credits you'd bought. The monthly "
        "ones reset on the 1st.",
    ),
    (
        CREDITS_EXHAUSTED_MESSAGE,
        "You've run out of AI credits, so this request stopped partway. Your credits reset at the "
        "start of next month.",
    ),
    (
        "Your plan allows 5 schedules, and you have 5. Delete one you no longer need, or upgrade "
        "your plan. Your existing schedules keep running.",
        "Your plan allows 5 schedules, and you have 5. Delete one you no longer need. Your "
        "existing schedules keep running.",
    ),
    (
        "Your plan keeps up to 3 skills and you have 3. Delete one or upgrade.",
        "Your plan keeps up to 3 skills and you have 3. Delete one.",
    ),
    (
        PLAN_SENTENCE,
        "Scheduled reports are part of the Core plan and up. Your schedules are kept until then.",
    ),
    (
        "This plan would create 9 tasks, but only 2 of your 50 monthly task creations remain. "
        "Upgrade your plan, or split the plan into a smaller one.",
        "This plan would create 9 tasks, but only 2 of your 50 monthly task creations remain. "
        "Split the plan into a smaller one.",
    ),
    (
        "File exceeds the 25 MB per-file limit for your plan. Upgrade your plan to upload larger "
        "files.",
        "File exceeds the 25 MB per-file limit for your plan.",
    ),
    ("Upgrade your plan.", app_words.NEUTRAL),
    ("Ask your team's owner to add you.", "Ask your team's owner to add you."),
    ("Buy milk. Then call.", "Buy milk. Then call."),
]


class _Refuses(AuthenticatedAPIView):
    authentication_classes: list = []
    permission_classes: list = []
    throttle_classes: list = []

    def get(self, request):
        return Response(
            {"error": "All used. Upgrade your plan to keep going.", "limit_reached": True},
            status=int(request.query_params.get("status", 429)),
        )


def _token(of_app: bool) -> AccessToken:
    token = AccessToken()
    if of_app:
        token[APP_GENERATION_CLAIM] = 0
    return token


class AppWordsTests(SimpleTestCase):
    def test_each_sentence_loses_only_the_part_about_buying(self):
        for said, to_app in CASES:
            with self.subTest(said):
                self.assertEqual(app_words.without_buying(said), to_app)
                self.assertIsNone(app_words.BUYING.search(to_app))

    def answer(self, of_app: bool, status: int = 429) -> dict:
        request = APIRequestFactory().get("/", {"status": status})
        force_authenticate(request, user=None, token=_token(of_app))
        return _Refuses.as_view()(request).data

    def test_what_a_person_named_is_no_offer(self):
        for said in (
            'A tag named "Upgrade" already exists in this project.',
            "There is no folder called 'buy credits'.",
        ):
            with self.subTest(said=said):
                self.assertEqual(app_words.without_buying(said), said)

    def test_only_the_apps_refusals_are_changed(self):
        self.assertEqual(self.answer(True)["error"], "All used.")
        self.assertIn("Upgrade", self.answer(False)["error"])
        # What is not a refusal is left as it is: it may carry what a person wrote.
        self.assertIn("Upgrade", self.answer(True, status=200)["error"])

    def test_a_tools_refusal_is_neutral_only_while_answering_the_app(self):
        said = "All used. Upgrade your plan to keep going."
        self.assertEqual(str(ToolError(said)), said)
        token = app_words.bind(True)
        try:
            self.assertEqual(str(ToolError(said)), "All used.")
        finally:
            app_words.reset(token)

    def streamed(self, for_app: bool) -> tuple[str, str]:
        seen = []

        def worker(emit, cancel_event):
            seen.append(str(ToolError("All used. Upgrade your plan to keep going.")))
            emit({"type": "error", "message": CREDITS_EXHAUSTED_MESSAGE})

        lines = [
            json.loads(line) for line in _stream_ndjson(worker, for_app=for_app) if line.strip()
        ]
        return next(e["message"] for e in lines if e.get("type") == "error"), seen[0]

    def test_an_answer_streamed_to_the_app(self):
        message, tool = self.streamed(True)
        self.assertNotIn("upgrade", message.lower())
        self.assertIn("AI credits", message)
        self.assertEqual(tool, "All used.")
        message, tool = self.streamed(False)
        self.assertEqual(message, CREDITS_EXHAUSTED_MESSAGE)
        self.assertIn("Upgrade", tool)
