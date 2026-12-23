"""MIP-3427: a new person with no invite gets their own workspace, once, and nobody else does.

`POST /api/v2/team/start/` is what the app asks after a person's team list loaded empty. These
tests pin who it refuses (a demo account, anyone who has or had a team, anyone invited or who
asked to join, a guest), that it makes exactly one team however often or however fast it is asked,
and how it words and saves the name.
"""

import hashlib
import secrets
import threading
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel
from origin.models.common.inbox_models import InboxItems
from origin.models.common.invite_models import TeamInvite
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.tests.test_base import BaseAPITestCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()
URL = "/api/v2/team/start/"


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _new_user(tag="newbie", **extra):
    return User.objects.create_user(
        username=tag, email=f"{tag}@example.com", password="testpass123", **extra
    )


class StartFirstWorkspaceMIP3427(BaseAPITestCase):
    def _start(self, user, **body):
        body.setdefault("team_name", "Ana's workspace")
        return _client(user).post(URL, body, format="json")

    def _teams_of(self, user):
        return TeamMaster.objects.filter(owner=user)

    # ---- the person who may -------------------------------------------------------------

    def test_a_new_person_gets_one_workspace_they_own_and_belong_to(self):
        user = _new_user()
        resp = self._start(user)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertTrue(resp.data["created"])
        details = resp.data["teamDetails"]
        self.assertEqual(details["teamName"], "Ana's workspace")
        self.assertEqual(details["teamOwnerId"], user.pk)
        team = TeamMaster.objects.get(team_id=details["teamId"])
        self.assertEqual(team.owner_id, user.pk)
        self.assertTrue(
            TeamMembers.objects.filter(team=team, attendee=user, is_deleted=False).exists()
        )
        # The same default every new team gets.
        self.assertTrue(Channel.objects.filter(team=team).exists())
        self.assertTrue(details["teamEmail"].endswith("@teams.genosai.dev"))

    def test_the_sample_data_comes_only_with_the_literal_true(self):
        on = self._start(_new_user("on"), with_starter=True)
        off = self._start(_new_user("off"), with_starter="yes")
        self.assertEqual(
            ProjectMaster.objects.filter(team_id=on.data["teamDetails"]["teamId"]).count(), 4
        )
        self.assertEqual(
            ProjectMaster.objects.filter(team_id=off.data["teamDetails"]["teamId"]).count(), 0
        )

    def test_it_is_listed_in_my_teams_at_once(self):
        user = _new_user()
        self._start(user)
        resp = _client(user).get("/api/v2/team/getMyTeams/", {"user_id": str(user.pk)})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data), 1)

    # ---- exactly one ---------------------------------------------------------------------

    def test_asking_twice_makes_one_team(self):
        user = _new_user()
        first = self._start(user)
        second = self._start(user)
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(second.data, {"created": False, "reason": "had_team"})
        self.assertEqual(self._teams_of(user).count(), 1)

    # ---- the people who must not get one ------------------------------------------------

    def _assert_refused(self, user, reason):
        before = TeamMaster.objects.count()
        resp = self._start(user)
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT, resp.data)
        self.assertEqual(resp.data, {"created": False, "reason": reason})
        self.assertEqual(TeamMaster.objects.count(), before, "a refusal must write nothing")

    def test_a_demo_account_is_refused(self):
        self._assert_refused(_new_user("demo-user", is_demo=True), "demo")

    def test_someone_in_a_team_is_refused(self):
        self._assert_refused(self.user2, "had_team")

    def test_someone_who_left_their_last_team_is_refused(self):
        user = _new_user("leaver")
        TeamMembers.objects.create(team=self.team, attendee=user, is_deleted=True)
        self._assert_refused(user, "had_team")

    def test_someone_who_owned_a_team_that_was_deleted_is_refused(self):
        user = _new_user("founder")
        TeamMaster.objects.create(
            team_name="Gone", team_email="gone@example.com", owner=user, is_deleted=True
        )
        self._assert_refused(user, "had_team")

    def test_an_invited_address_is_refused_in_any_state_and_any_case(self):
        for status_ in ("pending", "revoked", "accepted"):
            with self.subTest(status_):
                user = _new_user(f"inv-{status_}")
                TeamInvite.objects.create(
                    team=self.team,
                    invited_email=f"INV-{status_}@Example.com".lower(),
                    invited_by=self.user,
                    token_hash=hashlib.sha256(secrets.token_bytes(8)).hexdigest(),
                    expires_at=timezone.now() + timedelta(days=1),
                    status=status_,
                )
                self._assert_refused(user, "invite")

    def test_someone_who_asked_to_join_a_team_is_refused(self):
        for item_type in (1, 2):
            with self.subTest(item_type):
                user = _new_user(f"asker{item_type}")
                InboxItems.objects.create(
                    team=self.team,
                    sender=user,
                    receiver=self.user,
                    item_type=item_type,
                    item_body={},
                    is_read=False,
                    request_status="pending",
                )
                self._assert_refused(user, "join_request")

    def test_a_guest_is_refused(self):
        user = _new_user("guest")
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Shared", owner=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=user)
        self._assert_refused(user, "guest")

    def test_a_signed_out_caller_gets_nothing(self):
        resp = APIClient().post(URL, {"team_name": "x"}, format="json")
        self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    # ---- the name -----------------------------------------------------------------------

    def test_odd_names_are_tidied(self):
        # An empty name falls back to "My workspace"; the second person to fall back to it gets
        # the short suffix every taken name gets, so those are compared by prefix.
        cases = {
            "": "My workspace",
            None: "My workspace",
            "   \n\t ": "My workspace",
            "  Ana\n  Lee  ": "Ana Lee",
            "x" * 200: "x" * 60,
            "営業部のワークスペース": "営業部のワークスペース",
            "bell\u0007here": "bellhere",
        }
        for index, (raw, expected) in enumerate(cases.items()):
            with self.subTest(raw=raw):
                resp = self._start(_new_user(f"odd{index}"), team_name=raw)
                self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
                name = resp.data["teamDetails"]["teamName"]
                if raw == "bell\u0007here":
                    self.assertNotIn("\u0007", name)
                elif expected == "My workspace":
                    self.assertTrue(name.startswith("My workspace"), name)
                else:
                    self.assertEqual(name, expected)

    def test_a_taken_name_gets_a_short_suffix_and_still_succeeds(self):
        first = self._start(_new_user("ana1"))
        second = self._start(_new_user("ana2"))
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_201_CREATED, second.data)
        name = second.data["teamDetails"]["teamName"]
        self.assertTrue(name.startswith("Ana's workspace "), name)
        self.assertNotEqual(name, first.data["teamDetails"]["teamName"])

    def test_the_owner_is_always_the_caller(self):
        user = _new_user()
        resp = self._start(user, owner_id=str(self.user.pk))
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            TeamMaster.objects.get(team_id=resp.data["teamDetails"]["teamId"]).owner_id, user.pk
        )


class StartFirstWorkspaceRaceMIP3427(CheapFlushTransactionTestCase):
    """Two requests for one person at the same moment make one team (real threads, real locks)."""

    def test_two_simultaneous_requests_make_one_team(self):
        user = _new_user("racer")
        barrier = threading.Barrier(2)
        codes = []

        def ask():
            try:
                barrier.wait(timeout=10)
                resp = _client(user).post(URL, {"team_name": "Racer's workspace"}, format="json")
                codes.append(resp.status_code)
            finally:
                connection.close()

        threads = [threading.Thread(target=ask) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(sorted(codes), [status.HTTP_201_CREATED, status.HTTP_409_CONFLICT], codes)
        self.assertEqual(TeamMaster.objects.filter(owner=user).count(), 1)
        self.assertEqual(TeamMembers.objects.filter(attendee=user).count(), 1)
