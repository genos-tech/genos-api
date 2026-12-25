"""The conversation of an answer is told with its first byte (`X-Genos-Session`).

`done` carries `session_id` too, but an answer that is stopped, breaks off, fails or waits for an
approval sends no `done`. A client that only reads `done` then asks its next question without a
session, and the conversation on its screen is forked. The NDJSON events are not touched
(`test_agent_event_contract.py` pins them): it is a response header, on `/ask/` and `/decide/`.
"""

import uuid
from unittest.mock import patch

from django.test import override_settings

from origin.search_engine.agent_views import SESSION_HEADER
from origin.search_engine.models import AgentRun, AgentSession

from .test_base import BaseAPITestCase

ASK_URL = "/api/v2/agent/ask/"
DECIDE_URL = "/api/v2/agent/decide/"


class SessionHeaderTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()

    def _post(self, url, body, **headers):
        with (
            # The model is never reached, and no event is sent: the header must not need one.
            patch(
                "origin.search_engine.agent_views._stream_ndjson",
                side_effect=lambda *a, **k: iter([b""]),
            ),
            patch("origin.search_engine.agent_views.check_remaining", return_value=(True, 0, None)),
        ):
            return self.client.post(url, body, format="json", **headers)

    def _ask(self, **body):
        body = {"query": "What is open?", "team_id": str(self.team.team_id), **body}
        # As the phone app asks. A type the server does not list would be refused with 406.
        return self._post(ASK_URL, body, HTTP_ACCEPT="*/*")

    def test_a_new_conversation_is_told_before_any_event(self):
        response = self._ask(new_conversation=True)
        self.assertEqual(response.status_code, 200)
        session = AgentSession.objects.get(user_id=str(self.user.id))
        self.assertEqual(response[SESSION_HEADER], str(session.session_id))

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGINS=["https://web.example.com"]
    )
    def test_the_web_app_may_read_it_from_its_own_origin(self):
        body = {"query": "What is open?", "team_id": str(self.team.team_id)}
        allowed = self._post(ASK_URL, body, HTTP_ORIGIN="https://web.example.com")
        self.assertEqual(allowed["Access-Control-Allow-Origin"], "https://web.example.com")
        exposed = allowed["Access-Control-Expose-Headers"].lower().split(", ")
        self.assertIn(SESSION_HEADER.lower(), exposed)
        other = self._post(ASK_URL, body, HTTP_ORIGIN="https://elsewhere.example.com")
        self.assertNotIn("Access-Control-Expose-Headers", other.headers)

    def test_the_next_question_with_it_stays_in_the_conversation(self):
        first = self._ask(new_conversation=True)[SESSION_HEADER]
        response = self._ask(session_id=first, resume=True)
        self.assertEqual(response[SESSION_HEADER], first)
        self.assertEqual(AgentRun.objects.filter(session_id=first).count(), 2)

    def test_decide_tells_the_conversation_of_its_run(self):
        session = AgentSession.objects.create(
            team_id=str(self.team.team_id), user_id=str(self.user.id)
        )
        for owner, expected in ((session, str(session.session_id)), (None, None)):
            token = uuid.uuid4()
            run = AgentRun.objects.create(
                team_id=str(self.team.team_id),
                user_id=str(self.user.id),
                query="q",
                status="awaiting_approval",
                pending_approval_token=token,
                session=owner,
            )
            body = {
                "run_id": str(run.run_id),
                "approval_token": str(token),
                "decision": "reject",
            }
            response = self._post(DECIDE_URL, body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get(SESSION_HEADER), expected)
