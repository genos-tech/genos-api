"""Which answers `PUT /inbox/` gives a pending request, by the request's type (MIP-3461).

A join or note access request is approved by its approval call, which gives the access and
closes the request together; `PUT` may reject it. An ownership claim, a connection request and
a share offer are answered by their own endpoints alone. genos-sockets sends
`request_status: "approved"` after an approval call, so that call always leaves the request
approved, also when the person was already a member.
"""

from __future__ import annotations

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.tests.test_approvals_recheck import PROJECT_APPROVE, TEAM_APPROVE, Base

APPROVED_BY_CALL = (1, 2, 3, 4)
ANSWERED_BY_OWN_ENDPOINT = (5, 7, 8)
# Not join or access requests: `PUT` answers none of them, a type added later included.
OTHER_TYPES = (0, 6, 9, 10, 99)


class PutAnswerByTypeTests(Base):
    def _read(self, item):
        item.refresh_from_db()
        return item.is_read

    def test_a_join_or_access_request_is_not_approved_by_put(self):
        for item_type in APPROVED_BY_CALL:
            for answer in ("approved", ""):
                with self.subTest(item_type=item_type, answer=answer):
                    item = self._request(item_type, self.user2)

                    res = self._put(item, request_status=answer, is_read=True)

                    self.assertEqual(res.status_code, 400, res.data)
                    self.assertEqual(self._status(item), "pending")
                    self.assertFalse(self._read(item))

    def test_a_join_or_access_request_is_rejected_by_put(self):
        for item_type in APPROVED_BY_CALL:
            with self.subTest(item_type=item_type):
                item = self._request(item_type, self.user2)

                res = self._put(item, request_status="rejected", is_read=True)

                self.assertEqual(res.status_code, 200, res.data)
                self.assertEqual(self._status(item), "rejected")

    def test_a_claim_connection_or_share_keeps_its_answer_on_put(self):
        for item_type in ANSWERED_BY_OWN_ENDPOINT:
            for answer in ("approved", "rejected", ""):
                with self.subTest(item_type=item_type, answer=answer):
                    item = self._request(item_type, self.user2)

                    res = self._put(item, request_status=answer, is_read=True)

                    self.assertEqual(res.status_code, 400, res.data)
                    self.assertEqual(self._status(item), "pending")
                    self.assertFalse(self._read(item))

    def test_any_other_type_keeps_its_status_on_put(self):
        for item_type in OTHER_TYPES:
            with self.subTest(item_type=item_type):
                item = self._request(item_type, self.user2)

                res = self._put(item, request_status="approved")

                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(self._status(item), "pending")

    def test_a_claim_connection_or_share_is_still_marked_read(self):
        for item_type in ANSWERED_BY_OWN_ENDPOINT:
            with self.subTest(item_type=item_type):
                item = self._request(item_type, self.user2)

                res = self._put(item, is_read=True, request_status="pending")

                self.assertEqual(res.status_code, 200, res.data)
                self.assertTrue(self._read(item))


class AlreadyAMemberTests(Base):
    """The approval of a request whose sender is in already."""

    def _cases(self):
        def join_team():
            TeamMembers.objects.create(team=self.team, attendee=self.newcomer)

        def join_project():
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)

        return (
            ("team", TEAM_APPROVE, self._team_request, join_team),
            ("project", PROJECT_APPROVE, self._project_request, join_project),
        )

    def test_the_approval_marks_the_request_approved(self):
        for name, url, make, join in self._cases():
            with self.subTest(name):
                item = make()
                join()

                res = self._approve(url, item)

                self.assertEqual(res.status_code, 201, res.data)
                self.assertEqual(self._status(item), "approved")
                # What genos-sockets sends next.
                res = self._put(item, request_status="approved", is_read=True)
                self.assertEqual(res.status_code, 200, res.data)

    def test_a_rejected_request_stays_rejected(self):
        for name, url, make, join in self._cases():
            with self.subTest(name):
                item = make()
                join()
                self._put(item, request_status="rejected")

                res = self._approve(url, item)

                self.assertEqual(res.status_code, 201, res.data)
                self.assertEqual(self._status(item), "rejected")
