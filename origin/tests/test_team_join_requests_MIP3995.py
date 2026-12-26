"""MIP-3995: a person in no team asks one to let them in, over HTTP, and sees what became of it."""

import threading
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import realtime_push
from origin.tests.test_base import BaseAPITestCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()
URL = "/api/v2/team/join/requests/"
START = "/api/v2/team/start/"
APPROVE = "/api/v2/team/join/fromInbox/"


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _user(tag):
    return User.objects.create_user(
        username=tag, email=f"{tag}@example.com", password="testpass123"
    )


def _team(owner, name="Lindholm Museum"):
    team = TeamMaster.objects.create(
        team_name=name, team_email=f"{uuid.uuid4().hex}@teams.genosai.dev", owner=owner
    )
    TeamMembers.objects.create(team=team, attendee=owner)
    return team


class TeamJoinRequests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.owner, self.mika = _user("astrid"), _user("mika")
        self.lindholm = _team(self.owner)

    def ask(self, user=None, team_id=None, **extra):
        body = {"team_id": str(team_id or self.lindholm.team_id), **extra}
        return _client(user or self.mika).post(URL, body, format="json")

    def mine(self, user=None):
        resp = _client(user or self.mika).get(URL)
        self.assertEqual(resp.status_code, 200)
        return resp.data["requests"]

    def filed(self):
        return InboxItems.objects.filter(team=self.lindholm, item_type=1)

    def test_the_request_reaches_the_owner_and_waits(self):
        with (
            mock.patch.object(realtime_push, "push_inbox_changed") as live,
            mock.patch("origin.services.webpush_dispatch.schedule_push_for_inbox_item") as push,
        ):
            resp = self.ask()
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertTrue(resp.data["created"])
        self.assertEqual(resp.data["teamName"], "Lindholm Museum")
        item = self.filed().get()
        self.assertEqual((item.sender, item.receiver), (self.mika, self.owner))
        self.assertEqual((item.request_status, item.is_read), ("pending", False))
        push.assert_called_once_with(item)
        live.assert_any_call(self.owner.pk, self.lindholm.team_id)
        [one] = self.mine()
        self.assertEqual(
            (one["teamId"], one["teamName"], one["status"]),
            (str(self.lindholm.team_id), "Lindholm Museum", "waiting"),
        )
        # The person's own note of it, as the web app gets one.
        self.assertTrue(InboxItems.objects.filter(receiver=self.mika, item_type=0).exists())

    def test_the_caller_chooses_the_team_and_nothing_else(self):
        self.ask(receiver_id=str(self.mika.pk), sender_id=str(self.owner.pk), item_body=["forged"])
        item = self.filed().get()
        self.assertEqual((item.sender, item.receiver), (self.mika, self.owner))
        self.assertNotIn("forged", str(item.item_body))
        self.assertNotIn(self.mika.email, str(item.item_body))

    def test_a_request_that_waits_is_not_filed_twice(self):
        self.ask()
        again = self.ask()
        self.assertEqual((again.status_code, again.data["created"]), (201, False))
        self.assertEqual(self.filed().count(), 1)

    def test_the_owner_lets_them_in_and_nothing_waits_any_more(self):
        self.ask()
        item = self.filed().get()
        resp = _client(self.owner).post(
            APPROVE,
            {"team_id": str(self.lindholm.team_id), "item_id": item.item_id},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(self.mine(), [])
        member = self.ask()
        self.assertEqual((member.status_code, member.data["code"]), (409, "member"))

    def test_a_no_is_told_for_a_while_and_they_may_ask_again(self):
        self.ask()
        self.filed().update(request_status="rejected", ts_updated_at=timezone.now())
        self.assertEqual([one["status"] for one in self.mine()], ["declined"])
        self.filed().update(ts_updated_at=timezone.now() - timedelta(days=31))
        self.assertEqual(self.mine(), [])
        self.assertTrue(self.ask().data["created"])
        self.assertEqual([one["status"] for one in self.mine()], ["waiting"])

    def test_nobody_sees_what_another_person_asked(self):
        self.ask()
        self.assertEqual(self.mine(self.owner), [])
        self.assertEqual(self.mine(_user("stranger")), [])

    def test_an_id_that_names_no_team_is_not_found(self):
        gone = _team(self.owner, "Gone")
        orphan = _team(self.owner, "Orphan")
        TeamMaster.objects.filter(pk=gone.pk).update(is_deleted=True)
        TeamMaster.objects.filter(pk=orphan.pk).update(owner=None)
        for wrong in (uuid.uuid4(), gone.team_id, orphan.team_id, "Lindholm Museum", "' OR 1=1"):
            self.assertEqual(self.ask(team_id=wrong).status_code, 404, wrong)
        self.assertEqual(_client(self.mika).post(URL, {}, format="json").status_code, 404)
        self.assertEqual(_client(self.mika).post(URL, [1], format="json").status_code, 400)
        self.assertFalse(InboxItems.objects.filter(sender=self.mika).exists())

    def test_a_signed_out_caller_is_refused(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)
        self.assertEqual(APIClient().post(URL, {}, format="json").status_code, 401)

    def test_whoever_asked_gets_no_workspace_of_their_own(self):
        self.ask()
        resp = _client(self.mika).post(START, {"team_name": "Mika"}, format="json")
        self.assertEqual((resp.status_code, resp.data["reason"]), (409, "join_request"))

    def test_the_list_costs_one_query_however_long_it_is(self):
        for number in range(3):
            self.ask(team_id=_team(self.owner, f"Team {number}").team_id)
        client = _client(self.mika)
        with self.assertNumQueries(1):
            self.assertEqual(len(client.get(URL).data["requests"]), 3)


class TwoTaps(CheapFlushTransactionTestCase):
    def test_two_requests_at_once_file_one(self):
        owner, mika = _user("astrid"), _user("mika")
        team = _team(owner)
        gate = threading.Barrier(2)

        def ask():
            try:
                gate.wait(10)
                _client(mika).post(URL, {"team_id": str(team.team_id)}, format="json")
            finally:
                connection.close()

        taps = [threading.Thread(target=ask) for _ in range(2)]
        for tap in taps:
            tap.start()
        for tap in taps:
            tap.join(30)
        self.assertEqual(InboxItems.objects.filter(team=team, item_type=1).count(), 1)
