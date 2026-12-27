"""`POST /api/public/v1/tasks/` saves `assignee_id` and `due_date` (MIP-4130).

Both were in the spec and on the developers page, and both were silently dropped. The assignee is
held to the app's bar (the project's people or its team's) and has to be able to see the project.
"""

import datetime
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone

from origin.models.chat.unified_models import Activity, ActivityType
from origin.models.common.api_key_models import (
    SCOPE_READ,
    SCOPE_WRITE,
    ApiKey,
    generate_key,
    hash_key,
)
from origin.models.common.team_models import TeamMembers
from origin.models.common.usage_models import ModelUsageCounter
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.quota import TASK_CREATE_KEY
from origin.views.public.openapi import OPENAPI

from .test_base import BaseAPITestCase

User = get_user_model()

URL = "/api/public/v1/tasks/"
REFUSED = "assignee_id is not someone who can be assigned in this project."


class Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Public",
            owner=self.user,
            code="PUB",
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self._key()

    def _key(self, scope=SCOPE_WRITE):
        raw = generate_key()
        ApiKey.objects.create(
            user=self.user,
            name="k",
            prefix=raw[:11],
            key_hash=hash_key(raw),
            scope=scope,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {raw}")

    def _post(self, **body):
        return self.client.post(
            URL,
            {
                "title": "From an integration",
                "project_id": self.project.project_id,
                "team_id": str(self.team.team_id),
                **body,
            },
            format="json",
        )

    def _person(self, name, *, on_team=False, on_project=False, **fields):
        person = User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pass12345", **fields
        )
        if on_team:
            TeamMembers.objects.create(team=self.team, attendee=person)
        if on_project:
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=person)
        return person

    def _made(self):
        return TaskMaster.objects.filter(title="From an integration")


class SavedTests(Base):
    def test_both_are_saved_and_read_back(self):
        res = self._post(assignee_id=str(self.user2.id), due_date="2026-08-09")

        self.assertEqual(res.status_code, 201, res.data)
        task = TaskMaster.objects.get(task_id=res.data["id"])
        self.assertEqual(task.assignee_id, self.user2.id)
        self.assertEqual(task.due_date, datetime.date(2026, 8, 9))
        self.assertEqual(task.reporter_id, self.user.id)
        for body in (res.json(), self.client.get(f"{URL}{task.task_id}/").json()):
            self.assertEqual(body["assignee_id"], str(self.user2.id))
            self.assertEqual(body["due_date"], "2026-08-09")

    def test_absent_null_and_empty_mean_none(self):
        for extra in (
            {},
            {"assignee_id": None, "due_date": None},
            {"assignee_id": "", "due_date": ""},
        ):
            with self.subTest(extra=extra):
                res = self._post(**extra)
                self.assertEqual(res.status_code, 201, res.data)
                self.assertIsNone(res.data["assignee_id"])
                self.assertIsNone(res.data["due_date"])

    def test_the_new_assignee_is_told(self):
        res = self._post(assignee_id=str(self.user2.id))

        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(
            Activity.objects.filter(
                recipient=self.user2, activity_type=ActivityType.MENTION
            ).exists()
        )

    def test_the_keys_owner_may_take_the_task(self):
        res = self._post(assignee_id=str(self.user.id))

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["assignee_id"], str(self.user.id))

    def test_a_teammate_who_is_not_on_the_project_as_in_the_app(self):
        teammate = self._person("teammate", on_team=True)

        res = self._post(assignee_id=str(teammate.id))

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["assignee_id"], str(teammate.id))


class RefusedTests(Base):
    def _refused(self, assignee_id):
        res = self._post(assignee_id=assignee_id)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data, {"error": REFUSED})
        self.assertFalse(self._made().exists())

    def test_people_who_cannot_be_assigned_all_hear_the_same(self):
        stranger = self._person("stranger")
        gone = self._person("gone", on_team=True, on_project=True)
        User.objects.filter(id=gone.id).update(is_deleted=True)

        for name, person_id in (
            ("a stranger", stranger.id),
            ("nobody", uuid.uuid4()),
            ("a deleted account", gone.id),
        ):
            with self.subTest(name):
                self._refused(str(person_id))

    def test_a_teammate_cannot_be_assigned_in_a_hidden_project_they_cannot_see(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_private=True, is_hidden=True)
        teammate = self._person("teammate", on_team=True)

        self._refused(str(teammate.id))
        # A member of it can.
        res = self._post(assignee_id=str(self.user2.id))
        self.assertEqual(res.status_code, 201, res.data)

    def test_a_wrong_value_is_a_400_and_makes_no_task(self):
        cases = [("assignee_id", v) for v in ("abc", 123, ["x"], {"id": "x"}, True)] + [
            ("due_date", v)
            for v in ("tomorrow", "2026-13-01", "2026-02-30", "20260809", "2026-08-09T10:00", 5, [])
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                res = self._post(**{field: value})
                self.assertEqual(res.status_code, 400, res.data)
                self.assertIn(field, res.data["error"])
                self.assertFalse(self._made().exists())

    def test_a_refused_create_costs_nothing(self):
        self._post(assignee_id=str(uuid.uuid4()))
        self._post(due_date="soon")

        self.assertFalse(
            ModelUsageCounter.objects.filter(
                user_id=self.user.id, model_name=TASK_CREATE_KEY
            ).exists()
        )


class ErrorBodyTests(Base):
    """What the developers page and the spec say about error bodies."""

    def _schema(self, status):
        response = OPENAPI["paths"][URL]["post"]["responses"][status]
        ref = response["content"]["application/json"]["schema"]
        name = ref.get("$ref", "").rsplit("/", 1)[-1]
        return OPENAPI["components"]["schemas"][name] if name else ref

    def _assert_shape(self, res, status, key):
        self.assertEqual(res.status_code, status, res.data)
        self.assertEqual(set(res.data), {key})
        self.assertEqual(set(self._schema(str(status))["properties"]), {key})

    def test_the_apis_own_refusals_say_error(self):
        self._assert_shape(self._post(due_date="soon"), 400, "error")

    def test_a_bad_key_and_a_read_key_say_detail(self):
        self._key(scope=SCOPE_READ)
        self._assert_shape(self._post(), 403, "detail")

        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {generate_key()}")
        self._assert_shape(self._post(), 401, "detail")

    def test_the_patch_of_a_view_only_person_says_error(self):
        task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="t", status="Open", reporter=self.user
        )
        with mock.patch("origin.services.share_roles.is_view_only_project", return_value=True):
            res = self.client.patch(f"{URL}{task.task_id}/", {"title": "new"}, format="json")

        self.assertEqual(res.status_code, 403, res.data)
        self.assertIn("error", res.data)
        schema = OPENAPI["paths"][URL + "{task_id}/"]["patch"]["responses"]["403"]
        shapes = schema["content"]["application/json"]["schema"]["anyOf"]
        self.assertEqual([list(s["properties"]) for s in shapes], [["detail"], ["error"]])

    def test_an_archived_project_is_a_documented_409(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())

        res = self._post()

        self.assertEqual(res.status_code, 409, res.data)
        self.assertIn("error", res.data)
        self.assertIn("409", OPENAPI["paths"][URL]["post"]["responses"])

    def test_a_rate_limit_says_detail(self):
        with (
            mock.patch(
                "origin.views.public.permissions.PublicApiThrottle.allow_request",
                return_value=False,
            ),
            mock.patch("origin.views.public.permissions.PublicApiThrottle.wait", return_value=30),
        ):
            res = self._post()

        self.assertEqual(res.status_code, 429)
        self.assertEqual(set(res.data), {"detail"})
        # `oneOf`: the two shapes must not both fit one body.
        self.assertEqual(OPENAPI["components"]["schemas"]["Detail"]["required"], ["detail"])
        options = OPENAPI["paths"][URL]["post"]["responses"]["429"]["content"]["application/json"][
            "schema"
        ]["oneOf"]
        self.assertIn({"$ref": "#/components/schemas/Detail"}, options)
