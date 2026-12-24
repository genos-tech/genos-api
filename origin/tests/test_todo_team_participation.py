"""A to-do, a tag and a schedule are created only in a team the caller takes part in (MIP-3610).

The team id comes from the request, so each create asks `participates_in_team`: a member, a
project guest and a person admitted by a cross-team share may; anyone else is answered as for a
team that does not exist.

A deleted team takes none from anyone (MIP-3643), and no personal note or note folder either: the
note creates ask the same guard.

Moving a to-do to another day makes that day in the to-do's team, so it asks the same thing, on the
route and in `update_todo_item`.
"""

import uuid
from datetime import timedelta

from django.utils import timezone

from origin.models.chat.todo_models import ToDoCategory, ToDoGroup, ToDoItem, ToDoSchedule
from origin.models.common.team_models import TeamMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.search_engine.agent.tools import ToolContext, ToolForbidden
from origin.search_engine.agent.tools.update_todo_item import UPDATE_TODO_ITEM
from origin.services.external_grants import add_external_participants
from origin.tests.cross_team_fixtures import CrossTeamTestCase

ITEMS = "/api/v2/todo/items/"
CATEGORIES = "/api/v2/todo/categories/"
SCHEDULES = "/api/v2/todo/schedules/"


NOTES = "/api/v2/note/personal/"
NOTE_FOLDERS = "/api/v2/note/personal/folder/"


def _claim_url(schedule):
    return f"/api/v2/todo/schedules/{schedule.schedule_id}/claim/"


def _creates(team_id):
    """`(url, body)` of each route that takes the team from the request."""
    today = timezone.now().date().isoformat()
    return (
        (ITEMS, {"team_id": team_id, "local_date": today, "title": "Buy milk"}),
        (CATEGORIES, {"team_id": team_id, "name": "Errands"}),
        (
            SCHEDULES,
            {"team_id": team_id, "title": "Stretch", "rrule": "FREQ=DAILY", "start_date": today},
        ),
    )


class TodoCreateTeamTests(CrossTeamTestCase):
    def _post(self, user, url, body):
        self.authenticate(user)
        return self.client.post(url, body, format="json")

    def _guest(self):
        """A person with a project row in team A and no team row."""
        guest = self._user("guest")
        self.assertFalse(self._in_project(guest))
        ProjectMembers.objects.create(team=self.team_a, project=self.project, attendee=guest)
        return guest

    def _rows(self):
        return {
            model.__name__: model.objects.count()
            for model in (ToDoGroup, ToDoItem, ToDoCategory, ToDoSchedule)
        }

    def test_an_outsider_is_answered_as_for_an_unknown_team(self):
        before = self._rows()
        unknown = _creates(str(uuid.uuid4()))
        for (url, body), (_, unknown_body) in zip(_creates(str(self.team_a.team_id)), unknown):
            with self.subTest(url=url):
                res = self._post(self.c_owner, url, body)
                other = self._post(self.c_owner, url, unknown_body)

                self.assertEqual(res.status_code, 404, res.data)
                self.assertEqual((res.status_code, res.data), (other.status_code, other.data))
        self.assertEqual(self._rows(), before)

    def test_a_team_id_that_is_not_an_id_is_refused(self):
        before = self._rows()
        for url, body in _creates("not-a-team"):
            with self.subTest(url=url):
                self.assertEqual(self._post(self.c_owner, url, body).status_code, 404)
        self.assertEqual(self._rows(), before)

    def _assert_may_create(self, user):
        for url, body in _creates(str(self.team_a.team_id)):
            with self.subTest(url=url):
                res = self._post(user, url, body)
                self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(ToDoItem.objects.filter(group__team=self.team_a).count(), 1)
        self.assertEqual(ToDoCategory.objects.filter(team=self.team_a, user=user).count(), 1)
        self.assertEqual(ToDoSchedule.objects.filter(team=self.team_a, user=user).count(), 1)

    def test_a_member_may_create(self):
        self._assert_may_create(self.a_viewer)

    def test_a_project_guest_may_create(self):
        self._assert_may_create(self._guest())

    def test_a_person_admitted_by_a_share_may_create(self):
        _, grant = self.shared_chat()
        add_external_participants(grant, [self.b_viewer.id], self.b_owner)

        self._assert_may_create(self.b_viewer)

    # ── The create that takes the team from a schedule ──────────────────

    def _schedule(self, user):
        return ToDoSchedule.objects.create(
            team=self.team_a,
            user=user,
            title="Stretch",
            rrule="FREQ=DAILY",
            start_date=timezone.now().date(),
        )

    def test_a_claim_makes_no_todo_in_a_team_the_caller_has_left(self):
        schedule = self._schedule(self.c_owner)

        res = self._post(
            self.c_owner,
            _claim_url(schedule),
            {"date": timezone.now().date().isoformat(), "create_item": True},
        )

        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(ToDoItem.objects.count(), 0)
        self.assertEqual(ToDoGroup.objects.count(), 0)
        schedule.refresh_from_db()
        self.assertIsNone(schedule.last_materialized_date)

    def test_a_claim_still_makes_the_todo_for_a_member(self):
        schedule = self._schedule(self.a_viewer)

        res = self._post(
            self.a_viewer,
            _claim_url(schedule),
            {"date": timezone.now().date().isoformat(), "create_item": True},
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["claimed"])
        self.assertEqual(ToDoItem.objects.filter(group__team=self.team_a).count(), 1)

    # ── A deleted team ──────────────────────────────────────────────────

    def _delete_team_a(self):
        TeamMaster.objects.filter(team_id=self.team_a.team_id).update(is_deleted=True)

    def _everyone_who_takes_part(self):
        _, grant = self.shared_chat()
        add_external_participants(grant, [self.b_viewer.id], self.b_owner)
        return (self.a_owner, self.a_viewer, self._guest(), self.b_viewer)

    def test_a_deleted_team_is_answered_as_an_unknown_one(self):
        people = self._everyone_who_takes_part()
        self._delete_team_a()
        before = self._rows()
        unknown = _creates(str(uuid.uuid4()))
        for user in people:
            for (url, body), (_, unknown_body) in zip(_creates(str(self.team_a.team_id)), unknown):
                with self.subTest(user=user.username, url=url):
                    res = self._post(user, url, body)
                    other = self._post(user, url, unknown_body)

                    self.assertEqual(res.status_code, 404, res.data)
                    self.assertEqual((res.status_code, res.data), (other.status_code, other.data))
        self.assertEqual(self._rows(), before)

    def test_a_claim_makes_no_todo_in_a_deleted_team(self):
        schedule = self._schedule(self.a_viewer)
        self._delete_team_a()

        res = self._post(
            self.a_viewer,
            _claim_url(schedule),
            {"date": timezone.now().date().isoformat(), "create_item": True},
        )

        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(ToDoItem.objects.count(), 0)
        schedule.refresh_from_db()
        self.assertIsNone(schedule.last_materialized_date)

    def test_no_note_or_note_folder_is_created_in_a_deleted_team(self):
        self._delete_team_a()
        team_id = str(self.team_a.team_id)
        user_id = str(self.a_viewer.id)
        before = (PersonalNoteMaster.objects.count(), PersonalNoteFolder.objects.count())

        for url, body in (
            (NOTES, {"team_id": team_id, "user_id": user_id, "title": "T", "body": []}),
            (NOTE_FOLDERS, {"team_id": team_id, "user_id": user_id, "name": "F"}),
        ):
            with self.subTest(url=url):
                res = self._post(self.a_viewer, url, body)

                self.assertEqual(res.status_code, 404, res.data)
        after = (PersonalNoteMaster.objects.count(), PersonalNoteFolder.objects.count())
        self.assertEqual(after, before)


class TodoDayMoveTeamTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.day = timezone.now().date() - timedelta(days=3)
        self.next_day = self.day + timedelta(days=1)

    def _todo(self, user, team="team_a"):
        team = self.team_a if team == "team_a" else team
        group = ToDoGroup.objects.create(team=team, user=user, local_date=self.day)
        return ToDoItem.objects.create(group=group, title="Buy milk")

    def _guest(self):
        guest = self._user("guest")
        ProjectMembers.objects.create(team=self.team_a, project=self.project, attendee=guest)
        return guest

    def _shared_person(self):
        _, grant = self.shared_chat()
        add_external_participants(grant, [self.b_viewer.id], self.b_owner)
        return self.b_viewer

    def _delete_team_a(self):
        TeamMaster.objects.filter(team_id=self.team_a.team_id).update(is_deleted=True)

    def _patch(self, user, item, **body):
        self.authenticate(user)
        return self.client.patch(f"{ITEMS}{item.item_id}/", body, format="json")

    def _move(self, user, item):
        return self._patch(user, item, local_date=self.next_day.isoformat(), title="Moved")

    def _tool(self, user, item):
        ctx = ToolContext(team_id=str(self.team_a.team_id), user_id=str(user.id))
        args = {"item_id": item.item_id, "target_date": self.next_day.isoformat(), "title": "Moved"}
        return UPDATE_TODO_ITEM.run(args, ctx)

    def _unknown_team_answer(self, user):
        self.authenticate(user)
        body = {"team_id": str(uuid.uuid4()), "local_date": self.day.isoformat(), "title": "T"}
        res = self.client.post(ITEMS, body, format="json")
        return res.status_code, res.data

    def _assert_nothing_written(self, item):
        item.refresh_from_db()
        self.assertEqual((item.title, item.group.local_date), ("Buy milk", self.day))
        self.assertFalse(
            ToDoGroup.objects.filter(user=item.group.user, local_date=self.next_day).exists()
        )

    def _assert_move_refused(self, user, item):
        with self.subTest(user=user.username, surface="route"):
            res = self._move(user, item)

            self.assertEqual((res.status_code, res.data), self._unknown_team_answer(user))
            self.assertEqual(res.status_code, 404)
            self._assert_nothing_written(item)
        with self.subTest(user=user.username, surface="tool"):
            with self.assertRaisesMessage(ToolForbidden, "Team not found."):
                self._tool(user, item)
            self._assert_nothing_written(item)

    def test_a_person_who_takes_no_part_in_the_team_moves_nothing(self):
        self._assert_move_refused(self.c_owner, self._todo(self.c_owner))

    def test_nobody_moves_a_todo_of_a_deleted_team(self):
        people = (self.a_owner, self.a_viewer, self._guest(), self._shared_person())
        items = [self._todo(user) for user in people]
        self._delete_team_a()

        for user, item in zip(people, items):
            self._assert_move_refused(user, item)

    def test_a_todo_with_no_team_is_not_moved(self):
        item = self._todo(self.a_viewer, team=None)

        res = self._move(self.a_viewer, item)

        self.assertEqual(res.status_code, 404, res.data)
        self._assert_nothing_written(item)

    def test_whoever_takes_part_moves_their_todo(self):
        for user in (self.a_owner, self.a_viewer, self._guest(), self._shared_person()):
            with self.subTest(user=user.username, surface="route"):
                item = self._todo(user)

                res = self._move(user, item)

                self.assertEqual(res.status_code, 200, res.data)
                item.refresh_from_db()
                self.assertEqual(item.group.local_date, self.next_day)
            with self.subTest(user=user.username, surface="tool"):
                item.group.local_date = self.day
                item.group.save(update_fields=["local_date"])

                out = self._tool(user, item)

                self.assertEqual(out["local_date"], self.next_day.isoformat())
