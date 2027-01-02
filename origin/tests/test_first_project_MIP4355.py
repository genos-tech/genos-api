"""MIP-4355: "Write your first task or note" has a plain project to write in.

`POST /api/v2/project/first/` makes one when the person has none of their own, and finds the same
one every time after, however often or however fast it is asked.
"""

import threading

from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.first_project import FALLBACK_NAME, clean_name
from origin.services.project_manage import NAME_MAX, create_project
from origin.services.starter_seeder import create_starter_workspace
from origin.tests.test_base import BaseAPITestCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()
URL = "/api/v2/project/first/"


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _user(tag, **extra):
    return User.objects.create_user(
        username=tag, email=f"{tag}@example.com", password="testpass123", **extra
    )


def _team(owner, tag):
    team = TeamMaster.objects.create(
        team_name=f"{tag} team", team_email=f"{tag}-team@example.com", owner=owner
    )
    TeamMembers.objects.create(team=team, attendee=owner)
    return team


class FirstProjectMIP4355(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.person = _user("newperson")
        self.team = _team(self.person, "newperson")

    def _ask(self, user=None, **body):
        body.setdefault("team_id", str(self.team.team_id))
        body.setdefault("name", "My work")
        return _client(user or self.person).post(URL, body, format="json")

    def _projects(self):
        return ProjectMaster.objects.filter(team=self.team, is_deleted=False)

    def test_a_person_with_only_the_sample_projects_gets_one_plain_project(self):
        create_starter_workspace(self.person, self.team)
        before = self._projects().count()

        answer = self._ask(name="マイワーク")

        self.assertEqual(answer.status_code, status.HTTP_200_OK, answer.data)
        self.assertTrue(answer.data["created"])
        self.assertEqual(self._projects().count(), before + 1)
        project = ProjectMaster.objects.get(project_id=answer.data["projectId"])
        self.assertEqual(project.project_name, "マイワーク")
        self.assertEqual(project.owner_id, self.person.pk)
        self.assertTrue(
            ProjectMembers.objects.filter(project=project, attendee=self.person).exists()
        )
        self.assertIsNotNone(project.project_system_user_id)

    def test_the_project_is_private(self):
        """It is the person's own until they add someone (Ken, 2027-01-02)."""
        answer = self._ask()
        project = ProjectMaster.objects.get(project_id=answer.data["projectId"])
        self.assertTrue(project.is_private)

    def test_asking_again_finds_it_and_makes_nothing(self):
        first = self._ask()
        again = self._ask(name="Another name")

        self.assertEqual(again.data, {"projectId": first.data["projectId"], "created": False})
        self.assertEqual(self._projects().count(), 1)

    def test_a_project_they_already_have_is_used_and_their_own_comes_first(self):
        other = _user("colleague")
        TeamMembers.objects.create(team=self.team, attendee=other)
        theirs = create_project(team=self.team, owner=other, name="Colleague's")
        ProjectMembers.objects.create(team=self.team, project=theirs, attendee=self.person)
        self.assertEqual(self._ask().data, {"projectId": theirs.project_id, "created": False})

        own = create_project(team=self.team, owner=self.person, name="Mine")
        self.assertEqual(self._ask().data, {"projectId": own.project_id, "created": False})

    def test_an_archived_or_deleted_project_does_not_count(self):
        old = create_project(team=self.team, owner=self.person, name="Old")
        ProjectMaster.objects.filter(pk=old.pk).update(archived_at=timezone.now())
        gone = create_project(team=self.team, owner=self.person, name="Gone")
        ProjectMaster.objects.filter(pk=gone.pk).update(is_deleted=True)

        answer = self._ask()

        self.assertTrue(answer.data["created"])
        self.assertNotIn(answer.data["projectId"], (old.project_id, gone.project_id))

    def test_a_taken_name_gets_a_number(self):
        other = _user("colleague")
        TeamMembers.objects.create(team=self.team, attendee=other)
        create_project(team=self.team, owner=other, name="My work")

        answer = self._ask()

        project = ProjectMaster.objects.get(project_id=answer.data["projectId"])
        self.assertEqual(project.project_name, "My work 2")

    def test_the_name_is_tidied(self):
        self.assertEqual(clean_name("  My\n  work\x00 "), "My work")
        for nothing in ("", "   ", None, 5, ["x"]):
            self.assertEqual(clean_name(nothing), FALLBACK_NAME)
        self.assertLess(len(clean_name("x" * 500)), NAME_MAX)

    def test_a_stranger_gets_not_found_and_nothing_is_made(self):
        answer = self._ask(_user("stranger"))
        self.assertEqual(answer.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._projects().count(), 0)

    def test_a_demo_account_is_refused(self):
        User.objects.filter(pk=self.person.pk).update(is_demo=True)
        self.person.refresh_from_db()
        answer = self._ask()
        self.assertEqual(answer.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(self._projects().count(), 0)

    def test_signed_out_is_refused(self):
        answer = APIClient().post(URL, {"team_id": str(self.team.team_id)}, format="json")
        self.assertIn(answer.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))


class FirstProjectTwoAtOnceMIP4355(CheapFlushTransactionTestCase):
    def test_two_tabs_at_once_make_one_project(self):
        person = _user("twotabs")
        team = _team(person, "twotabs")
        answers = []
        start = threading.Barrier(2)

        def press():
            try:
                start.wait(timeout=10)
                answers.append(
                    _client(person).post(
                        URL, {"team_id": str(team.team_id), "name": "My work"}, format="json"
                    )
                )
            finally:
                connection.close()

        threads = [threading.Thread(target=press) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(sorted(a.data["created"] for a in answers), [False, True])
        self.assertEqual(len({a.data["projectId"] for a in answers}), 1)
        self.assertEqual(ProjectMaster.objects.filter(team=team).count(), 1)
