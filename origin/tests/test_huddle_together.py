"""Tasks and notes put on a call for everyone to open (MIP-3966): the call keeps ids only."""

from __future__ import annotations

import uuid

from origin.models.chat.unified_models import ChannelMember
from origin.tests.huddle_support import HuddleMixin
from origin.tests.test_base import BaseAPITestCase

TASK = {"kind": "task", "id": 41, "projectId": 3}
NOTE = {"kind": "note", "id": 7, "noteType": 2}


def url(huddle_id) -> str:
    return f"/api/v3/huddles/{huddle_id}/together/"


class TogetherBase(HuddleMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.row = self.enter(self.user)
        self.huddle = self.row.huddle
        self.push.reset_mock()

    def read(self, person, huddle=None):
        return self.as_user(person).get(url((huddle or self.huddle).pk))

    def put(self, person, body=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.as_user(person).post(url(self.huddle.pk), body or TASK, format="json")

    def take(self, person, body=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.as_user(person).delete(url(self.huddle.pk), body or TASK, format="json")

    def ids(self, answer):
        self.assertEqual(answer.status_code, 200, answer.content)
        return [(item["kind"], item["id"]) for item in answer.json()["items"]]


class TogetherTests(TogetherBase):
    def test_nothing_is_on_a_new_call(self):
        self.assertEqual(self.ids(self.read(self.user)), [])

    def test_a_person_who_joins_later_sees_what_is_on_it(self):
        self.put(self.user)
        self.enter(self.user2)

        answer = self.read(self.user2)

        self.assertEqual(answer.json()["items"], [{**TASK, "sharedBy": str(self.user.id)}])

    def test_only_ids_are_kept(self):
        body = {**NOTE, "title": "secret plans", "content": "the numbers"}

        answer = self.put(self.user, body)

        self.assertEqual(answer.json()["items"], [{**NOTE, "sharedBy": str(self.user.id)}])

    def test_the_newest_is_first_and_nothing_is_there_twice(self):
        self.put(self.user, TASK)
        self.put(self.user, NOTE)
        self.assertEqual(self.ids(self.put(self.user, TASK)), [("task", 41), ("note", 7)])

    def test_a_task_and_a_note_of_each_family_with_one_number_are_different(self):
        self.put(self.user, {"kind": "note", "id": 41, "noteType": 1})
        self.put(self.user, {"kind": "note", "id": 41, "noteType": 2})
        self.assertEqual(len(self.ids(self.put(self.user, TASK))), 3)

    def test_the_oldest_gives_way(self):
        for number in range(1, 13):
            answer = self.put(self.user, {**TASK, "id": number})
        self.assertEqual(self.ids(answer), [("task", n) for n in range(12, 2, -1)])

    def test_anybody_in_the_call_takes_one_off(self):
        self.put(self.user, TASK)
        self.put(self.user, NOTE)
        self.enter(self.user2)

        self.assertEqual(self.ids(self.take(self.user2, TASK)), [("note", 7)])

    def test_a_change_is_told_as_a_change_of_the_call(self):
        self.put(self.user)

        event, huddle, people = self.push.call_args.args
        self.assertEqual((event, huddle.pk), ("huddle.updated", self.huddle.pk))
        self.assertEqual([p["userId"] for p in people], [str(self.user.id)])

    def test_the_first_one_in_may_put_before_the_server_hears_of_them(self):
        chat = self.make_chat(self.user2, self.user)
        huddle_id = self.join(self.user2, chat).json()["huddle"]["huddleId"]

        with self.captureOnCommitCallbacks(execute=True):
            answer = self.as_user(self.user2).post(url(huddle_id), TASK, format="json")

        self.assertEqual(self.ids(answer), [("task", 41)])
        # Nobody is shown as in it yet, so there is nothing to tell the chat.
        self.push.assert_not_called()

    def test_what_is_not_an_id_is_refused(self):
        for body in (
            {},
            {"kind": "chat", "id": 1},
            {"kind": "task", "id": 1},
            {"kind": "task", "projectId": 1},
            {"kind": "task", "id": "1", "projectId": 1},
            {"kind": "task", "id": 0, "projectId": 1},
            {"kind": "task", "id": True, "projectId": 1},
            {"kind": "task", "id": 2**63, "projectId": 1},
            {"kind": "note", "id": 1},
            {"kind": "note", "id": 1, "noteType": 9},
            [TASK],
        ):
            with self.subTest(body=body):
                self.assertEqual(self.put(self.user, body or {"kind": ""}).status_code, 400)
        self.assertEqual(self.ids(self.read(self.user)), [])


class TogetherAccessTests(TogetherBase):
    def assert_all_refused(self, person):
        for answer in (self.read(person), self.put(person, NOTE), self.take(person)):
            self.assertEqual(answer.status_code, 404, answer.content)

    def test_somebody_in_the_chat_who_is_not_in_the_call(self):
        self.put(self.user)
        self.assert_all_refused(self.user2)

    def test_somebody_who_left_the_call(self):
        row = self.enter(self.user2)
        self.leave(row)
        self.assert_all_refused(self.user2)

    def test_somebody_who_lost_the_chat(self):
        self.enter(self.user2)
        ChannelMember.objects.filter(channel=self.chat, user=self.user2).delete()
        self.assert_all_refused(self.user2)

    def test_a_call_that_ended(self):
        self.put(self.user)
        self.finish(self.huddle)
        self.assert_all_refused(self.user)

    def test_a_call_that_does_not_exist(self):
        answer = self.as_user(self.user).get(url(uuid.uuid4()))
        self.assertEqual(answer.status_code, 404)

    def test_signed_out(self):
        self.assertEqual(self.client_class().get(url(self.huddle.pk)).status_code, 401)

    def test_while_huddles_are_off(self):
        with self.settings(HUDDLES_ENABLED=False):
            self.assert_all_refused(self.user)

    def test_outside_the_teams_that_have_huddles(self):
        with self.settings(HUDDLES_ONLY_TEAMS=frozenset()):
            self.assert_all_refused(self.user)
