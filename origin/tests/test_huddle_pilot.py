"""Huddles limited to some teams, for a pilot: `HUDDLES_ONLY_TEAMS` (MIP-3703)."""

from __future__ import annotations

import uuid

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from apis.settings import _huddle_only_teams
from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import huddle_repair
from origin.tests.huddle_support import LIVE_URL, NOW, HuddleMixin, webhook
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_fail_closed_config import _PROD_SECRETS, _fresh_python

A = uuid.UUID("1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed")
B = uuid.UUID("7c9e6679-7425-40de-944b-e07fc1f90ae7")


def read(value):
    return _huddle_only_teams(value, name="HUDDLES_ONLY_TEAMS")


class OnlyTeamsSettingTests(SimpleTestCase):
    def test_empty_is_every_team(self):
        self.assertIsNone(read(""))

    def test_one_or_more_ids(self):
        self.assertEqual(read(str(A)), {A})
        self.assertEqual(read(f"{A},{B}"), {A, B})
        self.assertEqual(read(f"  {str(A).upper()} , {B},\n"), {A, B})

    def test_anything_else_refuses_to_start(self):
        for value in (
            " ",
            "\n",
            ",",
            " , ",
            "none",
            "all",
            "*",
            "My test team",
            f"{A},My test team",
            f"{A};{B}",
            f"{A} {B}",
            f'"{A}"',
            f"{{{A}}}",
            f"urn:uuid:{A}",
            A.hex,
            str(A)[:-1],
            "42",
        ):
            with self.subTest(value=value), self.assertRaises(ImproperlyConfigured) as raised:
                read(value)
            # The name and never the value.
            self.assertEqual(
                str(raised.exception),
                "HUDDLES_ONLY_TEAMS must be team ids (UUIDs) separated by commas, or empty.",
            )

    def test_the_server_reads_it_at_start_also_while_huddles_are_off(self):
        code = "import apis.settings as s; print(s.HUDDLES_ONLY_TEAMS == frozenset([s.uuid.UUID"
        code += f"('{A}')]))"
        good = _fresh_python(code, HUDDLES_ONLY_TEAMS=str(A), **_PROD_SECRETS)
        bad = _fresh_python("import apis.settings", HUDDLES_ONLY_TEAMS=" ", **_PROD_SECRETS)

        self.assertEqual((good.returncode, good.stdout.strip()), (0, "True"), good.stderr)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("HUDDLES_ONLY_TEAMS must be team ids", bad.stderr)


class PilotTests(HuddleMixin, BaseAPITestCase):
    """`self.team` is the test team, with `user` (its owner) and `user2`."""

    def setUp(self):
        super().setUp()
        self.outsider = self.make_user("outsider")
        self.other_team = self.make_team(self.outsider)
        self.other_mate = self.make_user("other-mate")
        TeamMembers.objects.create(team=self.other_team, attendee=self.other_mate)
        self.other_chat = self.make_chat(self.outsider, self.other_mate, team=self.other_team)

    def only(self, *teams):
        return override_settings(HUDDLES_ONLY_TEAMS=frozenset(t.team_id for t in teams))

    def live(self, person):
        return self.as_user(person).get(LIVE_URL)

    def listed_channels(self, person):
        answer = self.live(person)
        self.assertEqual(answer.status_code, 200, answer.content)
        return {h["channelId"] for h in answer.json()["huddles"]}

    def assert_no_huddle_made(self, chat):
        self.assertFalse(Huddle.objects.filter(channel=chat).exists())
        self.assertFalse(HuddleParticipant.objects.filter(huddle__channel=chat).exists())

    def test_without_a_limit_every_team_has_huddles(self):
        self.enter(self.outsider, self.other_chat)

        self.assertEqual(self.join(self.user).status_code, 200)
        self.assertEqual(self.listed_channels(self.outsider), {str(self.other_chat.id)})

    def test_the_members_of_a_listed_team_join_and_see_their_calls(self):
        with self.only(self.team):
            self.enter(self.user)

            self.assertEqual(self.join(self.user2).status_code, 200)
            for person in (self.user, self.user2):
                self.assertEqual(self.listed_channels(person), {str(self.chat.id)})

    def test_everybody_else_is_answered_as_if_huddles_were_off(self):
        with override_settings(HUDDLES_ENABLED=False):
            off = self.join(self.outsider, self.other_chat)
        with self.only(self.team):
            answers = [self.join(self.outsider, self.other_chat), self.live(self.outsider)]

        for answer in answers:
            self.assertEqual((answer.status_code, answer.json()), (404, off.json()))
        self.create_room.assert_not_called()
        self.assert_no_huddle_made(self.other_chat)

    def test_a_guest_of_a_listed_team_neither_sees_nor_joins(self):
        chat = self.make_chat(self.user, self.outsider, is_external=True, is_private=True)
        with self.only(self.team):
            self.enter(self.user, chat)

            self.assertEqual(self.live(self.outsider).status_code, 404)
            self.assertEqual(self.join(self.outsider, chat).status_code, 404)

        self.assertFalse(HuddleParticipant.objects.filter(user=self.outsider).exists())

    def test_a_member_of_a_listed_team_has_no_huddle_in_another_teams_chat(self):
        TeamMembers.objects.create(team=self.other_team, attendee=self.user)
        shared = self.make_chat(self.outsider, self.user, team=self.other_team)
        self.enter(self.outsider, shared)
        self.enter(self.user)
        self.create_room.reset_mock()

        with self.only(self.team):
            self.assertEqual(self.join(self.user, shared).status_code, 404)
            self.assertEqual(self.listed_channels(self.user), {str(self.chat.id)})

        self.create_room.assert_not_called()

    def test_several_listed_teams(self):
        with self.only(self.team, self.other_team):
            self.enter(self.outsider, self.other_chat)

            self.assertEqual(self.join(self.user).status_code, 200)
            self.assertEqual(self.listed_channels(self.other_mate), {str(self.other_chat.id)})

    def test_the_owner_of_a_listed_team_needs_no_membership_row(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        with self.only(self.team):
            self.assertEqual(self.join(self.user).status_code, 200)
            self.assertEqual(self.live(self.user).status_code, 200)

    def test_somebody_who_left_the_listed_team_has_none(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        with self.only(self.team):
            self.assertEqual(self.join(self.user2).status_code, 404)
            self.assertEqual(self.live(self.user2).status_code, 404)

    def test_a_listed_team_that_was_closed_gives_nobody_huddles(self):
        TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)
        with self.only(self.team):
            self.assertEqual(self.live(self.user2).status_code, 404)
            self.assertEqual(self.join(self.user2).status_code, 404)

    def test_an_id_that_names_no_team_opens_nothing(self):
        with override_settings(HUDDLES_ONLY_TEAMS=frozenset([uuid.uuid4()])):
            self.assertEqual(self.join(self.user).status_code, 404)
            self.assertEqual(self.live(self.user).status_code, 404)

        self.assert_no_huddle_made(self.chat)

    def test_somebody_not_in_the_chat_learns_nothing_new(self):
        with self.only(self.team):
            theirs = self.join(self.outsider)
            members = self.join(self.user2, self.other_chat)

        self.assertEqual((theirs.status_code, members.status_code), (404, 404))

    def test_a_call_outside_the_limit_is_still_counted_and_closed(self):
        """What is already running when the limit is set: LiveKit's events and the repair go on."""
        row = self.enter(self.outsider, self.other_chat)
        with self.only(self.team):
            self.assertEqual(self.leave(row).json(), {"detail": "ok"})
            self.assertEqual(self.finish(row.huddle).json(), {"detail": "ok"})

        row.huddle.refresh_from_db()
        self.assertIsNotNone(row.huddle.ended_at)
        self.assertEqual(row.huddle.participant_seconds, 60)

    def test_the_webhook_and_the_repair_take_any_team(self):
        with self.only(self.team):
            row = self.enter_without_join(self.outsider)
            row.refresh_from_db()
            self.assertTrue(row.present)

            # LiveKit says that no room is open.
            Huddle.objects.filter(pk=row.huddle_id).update(
                created_at=row.huddle.created_at.replace(year=2000)
            )
            done = huddle_repair.repair()

        row.huddle.refresh_from_db()
        self.assertEqual(done.ended, 1)
        self.assertIsNotNone(row.huddle.ended_at)

    def enter_without_join(self, person):
        """A connection LiveKit reports for a team that is not listed."""
        huddle = Huddle.objects.create(
            channel=self.other_chat, team=self.other_team, room_sid=self.room_sid
        )
        row = HuddleParticipant.objects.create(huddle=huddle, user=person)
        self.post_hook(webhook("participant_joined", huddle, row, joined=NOW, at=NOW))
        return row
