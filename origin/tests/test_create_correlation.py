"""A to-do, a task and a personal note can be created with a `correlation_id` (MIP-3600).

A client that sent a create and got no answer sends it again with the same id and gets the item
the first send made: one item, counted once, announced once.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.chat.todo_models import ToDoItem
from origin.models.chat.unified_models import Activity, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.quota import NOTE_CREATE_KEY, TASK_CREATE_KEY, get_used_month
from origin.services import team_purge
from origin.services.account_deletion import delete_account
from origin.tests.test_base import BaseAPITestCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()

TODO_URL = "/api/v2/todo/items/"
TASK_URL = "/api/v2/task/"
NOTE_URL = "/api/v2/note/personal/"
QUOTA = "origin.views.utils.quota_guards.check_remaining_monthly"


def _project(team, owner, *members):
    project = ProjectMaster.objects.create(
        team=team,
        project_name="Website Redesign",
        code="WRD",
        owner=owner,
        project_system_user=owner,
    )
    for member in (owner, *members):
        ProjectMembers.objects.create(team=team, project=project, attendee=member)
    return project


def _todo_body(team, **extra):
    return {
        "team_id": str(team.team_id),
        "local_date": "2026-03-04",
        "title": "Buy milk",
        **extra,
    }


def _task_body(project, user, **extra):
    return {
        "team": str(project.team_id),
        "project": project.project_id,
        "assignee": str(user.id),
        "reporter": str(user.id),
        "title": "Ship it",
        "priority": "Normal",
        "effort_level": "Low",
        "status": "Open",
        "content": [],
        "due_date": None,
        "links": [],
        "tags": [],
        "is_init_task": False,
        **extra,
    }


def _note_body(team, user, **extra):
    return {
        "team_id": str(team.team_id),
        "user_id": str(user.id),
        "title": "Idea",
        "body": [],
        **extra,
    }


class _Routes(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = _project(self.team, self.user, self.user2)
        self.authenticate()

    def _post(self, url, body):
        return self.client.post(url, body, format="json")

    def _todo(self, **extra):
        return self._post(TODO_URL, _todo_body(self.team, **extra))

    def _task(self, user=None, **extra):
        return self._post(TASK_URL, _task_body(self.project, user or self.user, **extra))

    def _note(self, user=None, **extra):
        return self._post(NOTE_URL, _note_body(self.team, user or self.user, **extra))

    def _used(self, key, user=None):
        return get_used_month(str((user or self.user).id), key)


class TodoReplayTests(_Routes):
    def test_the_same_id_returns_the_first_item(self):
        cid = str(uuid.uuid4())
        first = self._todo(correlation_id=cid)
        again = self._todo(correlation_id=cid)

        self.assertEqual((first.status_code, again.status_code), (201, 201), again.data)
        self.assertEqual(again.data, first.data)
        self.assertEqual(ToDoItem.objects.count(), 1)

    def test_without_an_id_two_sends_make_two(self):
        self.assertEqual(self._todo().status_code, 201)
        self.assertEqual(self._todo(correlation_id=None).status_code, 201)
        self.assertEqual(self._todo(correlation_id="").status_code, 201)
        self.assertEqual(ToDoItem.objects.count(), 3)

    def test_another_persons_id_is_their_own(self):
        cid = str(uuid.uuid4())
        mine = self._todo(correlation_id=cid)
        self.authenticate(self.user2)
        theirs = self._todo(correlation_id=cid, title="Theirs")

        self.assertEqual(theirs.status_code, 201, theirs.data)
        self.assertEqual(theirs.data["title"], "Theirs")
        self.assertEqual(ToDoItem.objects.count(), 2)
        self.assertEqual(mine.data["title"], "Buy milk")

    def test_an_id_that_is_not_a_uuid_creates_nothing(self):
        for bad in ("abc", 12, ["x"], {"a": 1}, True):
            res = self._todo(correlation_id=bad)
            self.assertEqual(res.status_code, 400, (bad, res.data))
        self.assertEqual(ToDoItem.objects.count(), 0)

    def test_a_deleted_item_is_not_made_again(self):
        cid = str(uuid.uuid4())
        first = self._todo(correlation_id=cid)
        ToDoItem.objects.all().delete()

        again = self._todo(correlation_id=cid)

        self.assertEqual(again.status_code, 410, again.data)
        self.assertEqual(again.data["code"], "correlation_item_unavailable")
        self.assertNotIn(first.data["title"], str(again.data))
        self.assertEqual(ToDoItem.objects.count(), 0)

    def test_a_refused_create_leaves_the_id_free(self):
        cid = str(uuid.uuid4())
        refused = self._todo(correlation_id=cid, parent_item_id=999999)
        self.assertEqual(refused.status_code, 400, refused.data)

        res = self._todo(correlation_id=cid)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(ToDoItem.objects.count(), 1)


class TaskReplayTests(_Routes):
    def test_the_same_id_returns_the_first_task_and_counts_it_once(self):
        cid = str(uuid.uuid4())
        first = self._task(correlation_id=cid)
        again = self._task(correlation_id=cid)

        self.assertEqual((first.status_code, again.status_code), (201, 201), again.data)
        self.assertEqual(again.data["task"]["task_id"], first.data["task"]["task_id"])
        self.assertEqual(again.data["task"]["displayId"], first.data["task"]["displayId"])
        self.assertEqual(set(again.data), set(first.data))
        self.assertEqual(set(again.data["task"]), set(first.data["task"]))
        self.assertEqual(TaskMaster.objects.count(), 1)
        self.assertEqual(self._used(TASK_CREATE_KEY), 1)

    def test_nothing_is_announced_again_and_the_answer_names_the_same_people(self):
        # The app tells mentioned people from the answer it receives, so the resend of an answer
        # that was lost has to name them; the server itself posts and records nothing.
        cid = str(uuid.uuid4())
        mention = [
            {
                "type": "paragraph",
                "content": [{"type": "mention", "props": {"userId": str(self.user2.id)}}],
            }
        ]
        first = self._task(correlation_id=cid, content=mention)
        self.assertEqual(first.data["newly_mentioned_user_ids"], [str(self.user2.id)])
        told = (Message.objects.count(), Activity.objects.count())

        with mock.patch("origin.views.task.task_views.post_task_created_card") as card:
            again = self._task(correlation_id=cid, content=mention)

        card.assert_not_called()
        for key in (
            "newly_mentioned_user_ids",
            "all_mentioned_user_ids",
            "removed_user_ids",
        ):
            self.assertEqual(again.data[key], first.data[key], key)
        self.assertEqual((Message.objects.count(), Activity.objects.count()), told)

    def test_the_first_task_comes_back_at_the_monthly_limit(self):
        cid = str(uuid.uuid4())
        first = self._task(correlation_id=cid)

        with mock.patch(QUOTA, return_value=(False, 5, 5)):
            again = self._task(correlation_id=cid)
            other = self._task(correlation_id=str(uuid.uuid4()))

        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual(again.data["task"]["task_id"], first.data["task"]["task_id"])
        self.assertEqual(other.status_code, 429, other.data)

    def test_the_first_task_comes_back_after_its_project_was_archived(self):
        cid = str(uuid.uuid4())
        first = self._task(correlation_id=cid)
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())

        again = self._task(correlation_id=cid)

        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual(again.data["task"]["task_id"], first.data["task"]["task_id"])

    def test_a_task_the_person_can_no_longer_open_is_not_returned(self):
        cid = str(uuid.uuid4())
        self.authenticate(self.user2)
        self.assertEqual(self._task(user=self.user2, correlation_id=cid).status_code, 201)
        ProjectMembers.objects.filter(attendee=self.user2).delete()
        TeamMembers.objects.filter(attendee=self.user2).update(is_deleted=True)

        again = self._task(user=self.user2, correlation_id=cid)

        self.assertEqual(again.status_code, 410, again.data)
        self.assertNotIn("Ship it", str(again.data))
        self.assertEqual(TaskMaster.objects.count(), 1)

    def test_a_deleted_task_is_not_made_again(self):
        cid = str(uuid.uuid4())
        self._task(correlation_id=cid)
        TaskMaster.objects.update(is_deleted=True)

        again = self._task(correlation_id=cid)

        self.assertEqual(again.status_code, 410, again.data)
        self.assertEqual(TaskMaster.objects.count(), 1)

    def test_a_refused_create_leaves_the_id_free(self):
        cid = str(uuid.uuid4())
        refused = self._task(correlation_id=cid, status="Nonsense")
        self.assertEqual(refused.status_code, 400, refused.data)

        res = self._task(correlation_id=cid)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(TaskMaster.objects.count(), 1)


class NoteReplayTests(_Routes):
    def test_the_same_id_returns_the_first_note_and_counts_it_once(self):
        cid = str(uuid.uuid4())
        first = self._note(correlation_id=cid)
        again = self._note(correlation_id=cid)

        self.assertEqual((first.status_code, again.status_code), (201, 201), again.data)
        self.assertEqual(again.data, first.data)
        self.assertEqual(PersonalNoteMaster.objects.count(), 1)
        self.assertEqual(NotePermissionMaster.objects.count(), 1)
        self.assertEqual(self._used(NOTE_CREATE_KEY), 1)

    def test_the_first_note_comes_back_at_the_monthly_limit(self):
        cid = str(uuid.uuid4())
        first = self._note(correlation_id=cid)

        with mock.patch(QUOTA, return_value=(False, 5, 5)):
            again = self._note(correlation_id=cid)

        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual(again.data["noteId"], first.data["noteId"])

    def test_a_note_the_person_can_no_longer_open_is_not_returned(self):
        cid = str(uuid.uuid4())
        self._note(correlation_id=cid)
        NotePermissionMaster.objects.all().delete()

        again = self._note(correlation_id=cid)

        self.assertEqual(again.status_code, 410, again.data)
        self.assertNotIn("Idea", str(again.data))
        self.assertEqual(PersonalNoteMaster.objects.count(), 1)

    def test_a_deleted_note_is_not_made_again(self):
        cid = str(uuid.uuid4())
        self._note(correlation_id=cid)
        PersonalNoteMaster.objects.all().delete()

        again = self._note(correlation_id=cid)

        self.assertEqual(again.status_code, 410, again.data)
        self.assertEqual(PersonalNoteMaster.objects.count(), 0)

    def test_an_id_used_for_another_kind_of_item_creates_nothing(self):
        cid = str(uuid.uuid4())
        self._todo(correlation_id=cid)

        res = self._note(correlation_id=cid)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["code"], "correlation_id_reused")
        self.assertEqual(PersonalNoteMaster.objects.count(), 0)


class CleanUpTests(_Routes):
    def test_ids_older_than_30_days_are_removed(self):
        from origin.models.common.create_correlation_models import CreateCorrelation

        old, new = str(uuid.uuid4()), str(uuid.uuid4())
        self._todo(correlation_id=old)
        self._todo(correlation_id=new)
        now = timezone.now()
        CreateCorrelation.objects.filter(correlation_id=old).update(
            ts_created_at=now - timedelta(days=30, minutes=1)
        )
        CreateCorrelation.objects.filter(correlation_id=new).update(
            ts_created_at=now - timedelta(days=29)
        )

        call_command("prune_housekeeping", "--only", "create_correlations", "--apply")

        self.assertEqual(
            [str(c) for c in CreateCorrelation.objects.values_list("correlation_id", flat=True)],
            [new],
        )

    def test_account_deletion_removes_the_persons_ids(self):
        from origin.models.common.create_correlation_models import CreateCorrelation

        self.authenticate(self.user2)
        self._todo(correlation_id=str(uuid.uuid4()))
        self._task(user=self.user2, correlation_id=str(uuid.uuid4()))
        self._note(user=self.user2, correlation_id=str(uuid.uuid4()))
        self.authenticate()
        self._todo(correlation_id=str(uuid.uuid4()))

        delete_account(self.user2)

        self.assertEqual(
            list(CreateCorrelation.objects.values_list("user_id", flat=True)), [self.user.id]
        )


class _Committed(CheapFlushTransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="one", email="one@example.com", password="x")
        self.team = TeamMaster.objects.create(
            team_name="T", team_email="t@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=self.team, attendee=self.user)
        self.project = _project(self.team, self.user)

    def _client(self):
        client = APIClient()
        token = RefreshToken.for_user(self.user).access_token
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client


class TeamPurgeTests(_Committed):
    def test_a_purged_team_takes_its_ids_with_it(self):
        from origin.models.common.create_correlation_models import CreateCorrelation

        client = self._client()
        for url, body in (
            (TODO_URL, _todo_body(self.team)),
            (TASK_URL, _task_body(self.project, self.user)),
            (NOTE_URL, _note_body(self.team, self.user)),
        ):
            res = client.post(url, {**body, "correlation_id": str(uuid.uuid4())}, format="json")
            self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(CreateCorrelation.objects.filter(team=self.team).count(), 3)
        TeamMembers.objects.filter(team=self.team).update(is_deleted=True)
        TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)

        with mock.patch("origin.services.collab_push.forget_document", return_value=True):
            outcome = team_purge.purge_team(self.team.team_id)

        self.assertTrue(outcome.purged)
        self.assertEqual(CreateCorrelation.objects.count(), 0)


class SameMomentTests(_Committed):
    """Two real requests on two database connections."""

    def _cases(self):
        return (
            ("todo", TODO_URL, _todo_body(self.team), ToDoItem, None),
            ("task", TASK_URL, _task_body(self.project, self.user), TaskMaster, TASK_CREATE_KEY),
            (
                "note",
                NOTE_URL,
                _note_body(self.team, self.user),
                PersonalNoteMaster,
                NOTE_CREATE_KEY,
            ),
        )

    def _run(self, url, body, results):
        try:
            res = self._client().post(url, body, format="json")
            results.append((res.status_code, res.data))
        except Exception as exc:  # noqa: BLE001 - the assertion shows it
            results.append(("raised", repr(exc)))
        finally:
            connections.close_all()

    def _assert_one(self, results, model, usage_key, before):
        self.assertEqual([code for code, _ in results], [201, 201], results)
        # One item, named by both answers (a task's later fields may have moved on).
        ids = {
            data.get("itemId") or data.get("noteId") or data["task"]["task_id"]
            for _, data in results
        }
        self.assertEqual(ids, {model.objects.get().pk})
        if usage_key:
            self.assertEqual(get_used_month(str(self.user.id), usage_key), before + 1)

    def test_both_sends_find_nothing_yet_and_one_item_is_made(self):
        from origin.services import create_correlation

        find = create_correlation._find
        for name, url, body, model, usage_key in self._cases():
            with self.subTest(name):
                barrier = threading.Barrier(2, timeout=20)
                seen = threading.local()

                def both_look_first(*args):
                    row = find(*args)
                    if not getattr(seen, "waited", False):
                        seen.waited = True
                        barrier.wait()
                    return row

                body = {**body, "correlation_id": str(uuid.uuid4())}
                before = get_used_month(str(self.user.id), usage_key) if usage_key else 0
                results: list = []
                with mock.patch.object(create_correlation, "_find", both_look_first):
                    threads = [
                        threading.Thread(target=self._run, args=(url, body, results))
                        for _ in range(2)
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(60)
                self._assert_one(results, model, usage_key, before)

    def test_the_second_send_waits_for_a_first_that_is_still_writing(self):
        from origin.services import create_correlation

        take = create_correlation.Claim.take
        for name, url, body, model, usage_key in self._cases():
            with self.subTest(name):
                claimed, release = threading.Event(), threading.Event()
                calls = []

                def hold_the_first(claim):
                    calls.append(claim)
                    first = len(calls) == 1
                    take(claim)
                    if first:
                        claimed.set()
                        release.wait(20)

                body = {**body, "correlation_id": str(uuid.uuid4())}
                before = get_used_month(str(self.user.id), usage_key) if usage_key else 0
                results: list = []
                with mock.patch.object(create_correlation.Claim, "take", hold_the_first):
                    one = threading.Thread(target=self._run, args=(url, body, results))
                    one.start()
                    self.assertTrue(claimed.wait(20))
                    two = threading.Thread(target=self._run, args=(url, body, results))
                    two.start()
                    waiting = self._a_statement_is_waiting_for_a_lock()
                    release.set()
                    one.join(60)
                    two.join(60)
                self.assertTrue(waiting, results)
                self._assert_one(results, model, usage_key, before)

    def _a_statement_is_waiting_for_a_lock(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
                if cursor.fetchone()[0]:
                    return True
            time.sleep(0.05)
        return False
