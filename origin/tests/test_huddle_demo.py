"""No huddles in the demo (MIP-3543): not in a demo workspace, and not for a demo visitor."""

from __future__ import annotations

from django.test import override_settings

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.tests.huddle_support import HuddleMixin
from origin.tests.test_base import BaseAPITestCase


class HuddleDemoTests(HuddleMixin, BaseAPITestCase):
    def demo_team(self):
        TeamMaster.objects.filter(pk=self.team.pk).update(is_demo=True)

    def demo_visitor(self, person):
        person.is_demo = True
        person.save(update_fields=["is_demo"])

    def assert_refused(self, answer):
        self.assertEqual(answer.status_code, 403, answer.content)
        self.assertEqual(answer.json()["code"], "huddle_demo")
        self.create_room.assert_not_called()
        self.assertEqual(Huddle.objects.count(), 0)
        self.assertEqual(HuddleParticipant.objects.count(), 0)

    def test_nobody_starts_a_huddle_in_a_demo_workspace(self):
        self.demo_team()

        self.assert_refused(self.join(self.user))

    def test_a_demo_visitor_starts_no_huddle_in_another_workspace(self):
        self.demo_visitor(self.user)

        self.assert_refused(self.join(self.user))

    def test_a_demo_visitor_does_not_join_a_running_huddle(self):
        self.enter(self.user)
        self.demo_visitor(self.user2)
        self.create_room.reset_mock()

        answer = self.join(self.user2)

        self.assertEqual(answer.status_code, 403, answer.content)
        self.assertEqual(answer.json()["code"], "huddle_demo")
        self.create_room.assert_not_called()
        self.assertFalse(HuddleParticipant.objects.filter(user=self.user2).exists())

    def test_an_ordinary_person_in_an_ordinary_workspace_still_joins(self):
        self.demo_visitor(self.user2)

        answer = self.join(self.user)

        self.assertEqual(answer.status_code, 200, answer.content)
        self.create_room.assert_called_once()

    def test_somebody_outside_a_demo_chat_is_still_told_it_is_not_found(self):
        self.demo_team()
        outsider = self.make_user("outsider")
        TeamMembers.objects.create(team=self.team, attendee=outsider)
        for visitor in (False, True):
            if visitor:
                self.demo_visitor(outsider)

            answer = self.join(outsider)

            self.assertEqual(answer.status_code, 404, answer.content)
            self.assertNotIn(b"huddle_demo", answer.content)
        self.create_room.assert_not_called()

    def test_with_huddles_off_the_demo_gets_404_like_everybody(self):
        self.demo_team()
        self.demo_visitor(self.user)

        with override_settings(HUDDLES_ENABLED=False):
            answer = self.join(self.user)

        self.assertEqual(answer.status_code, 404, answer.content)
        self.create_room.assert_not_called()
