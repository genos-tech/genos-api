"""A call that did not answer the request says so (`answeredNow: false`).

The team and project approval calls answer 201 for someone who is already in, whatever state the
request is in, and `PUT /inbox/` accepts the answer a request already has. genos-sockets tells
the requester only when the call says it answered the request.
"""

from __future__ import annotations

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.tests.test_approvals_recheck import PROJECT_APPROVE, TEAM_APPROVE, Base


class AnsweredNowTests(Base):
    def _cases(self):
        def join_team():
            TeamMembers.objects.create(team=self.team, attendee=self.newcomer)

        def join_project():
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)

        return (
            ("team", TEAM_APPROVE, self._team_request, join_team),
            ("project", PROJECT_APPROVE, self._project_request, join_project),
        )

    def _answered_now(self, res):
        self.assertIn(res.status_code, (200, 201), res.data)
        return res.data.get("answeredNow", True)

    def test_an_approval_answers_the_request_once(self):
        for name, url, make, _ in self._cases():
            with self.subTest(name):
                item = make()

                self.assertIs(self._answered_now(self._approve(url, item)), True)
                self.assertIs(self._answered_now(self._approve(url, item)), False)
                # What genos-sockets sends after the approval.
                res = self._put(item, request_status="approved", is_read=True)
                self.assertIs(self._answered_now(res), False)

    def test_an_approval_for_someone_already_in_answers_a_pending_request_once(self):
        for name, url, make, join in self._cases():
            with self.subTest(name):
                item = make()
                join()

                self.assertIs(self._answered_now(self._approve(url, item)), True)
                self.assertIs(self._answered_now(self._approve(url, item)), False)

    def test_an_approval_of_a_rejected_request_for_someone_already_in_answers_nothing(self):
        for name, url, make, join in self._cases():
            with self.subTest(name):
                item = make()
                self._put(item, request_status="rejected")
                join()

                self.assertIs(self._answered_now(self._approve(url, item)), False)
                self.assertEqual(self._status(item), "rejected")

    def test_a_rejection_answers_the_request_once(self):
        for name, _, make, _join in self._cases():
            with self.subTest(name):
                item = make()

                first = self._put(item, request_status="rejected", is_read=True)
                again = self._put(item, request_status="rejected", is_read=True)

                self.assertIs(self._answered_now(first), True)
                self.assertIs(self._answered_now(again), False)

    def test_marking_read_says_nothing_about_an_answer(self):
        item = self._team_request()

        self.assertNotIn("answeredNow", self._put(item, is_read=True).data)
