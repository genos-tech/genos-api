"""The time a member left a direct chat's first team is kept on the chat (MIP-3741).

`writer` and `reader` are both on two teams: `host`, where their direct chat is started, and
`second`. `ChannelDirectPair.host_left_at` holds the earliest stored time one of the two left
`host`, so the rule of `test_direct_chat_host_team` needs neither a message in the chat nor the
security log.
"""

from datetime import timedelta
from importlib import import_module

from django.apps import apps
from django.utils import timezone

from origin.models.chat.unified_models import ChannelDirectPair, Message
from origin.models.common.content_report_models import ContentReport
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.account_deletion import delete_account
from origin.services.team_membership import add_project_guest, remove_team_member
from origin.services.team_purge import purge_team
from origin.tests.test_direct_chat_host_team import LEAVE_PROJECT, REPORTS, _HostBase
from origin.tests.test_kept_direct_chats import CHANNELS


def _backfill():
    """What the migration does to the chats that exist when it runs."""
    migration = import_module("origin.migrations.0342_direct_chat_host_left_at")
    migration.fill(apps, None)


class _LeftAtBase(_HostBase):
    def _left_at(self, channel_id=None):
        return ChannelDirectPair.objects.get(channel_id=channel_id or self.dm).host_left_at

    def _forget_what_the_chat_holds(self):
        """The chats as they are before the migration, with no marks either."""
        ChannelDirectPair.objects.update(host_left_at=None)
        Message.all_rows.update(metadata={})

    def _project(self, code):
        return ProjectMaster.objects.create(
            team=self.host,
            project_name=code,
            code=code,
            owner=self.boss,
            project_system_user=self.boss,
        )

    def _seat(self, person, project):
        with self.captureOnCommitCallbacks(execute=True):
            add_project_guest(self.host.team_id, project.project_id, person.id)

    def _leave_project(self, person, project):
        self.authenticate(person)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                LEAVE_PROJECT,
                {
                    "team_id": str(self.host.team_id),
                    "project_id": project.project_id,
                    "attendee_id": str(person.id),
                },
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content[:300])

    def _guest_chat(self):
        """A direct chat of `writer` with a guest of `host`, on one project seat."""
        guest = self._person("guest")
        TeamMembers.objects.create(team=self.second, attendee=guest)
        project = self._project("KSK")
        self._seat(guest, project)
        return guest, project, self._start_dm(self.host, self.writer, guest)


class NothingWrittenYetTests(_LeftAtBase):
    """Somebody leaves and comes back before the chat has a message."""

    def test_a_return_keeps_the_time(self):
        self._leave(self.writer, self.host)
        self._join(self.writer, self.host)
        self._prune_log()
        self._say(self.writer, self.dm, "after the return")

        self.assertEqual(self._exported(), {})

    def test_after_a_removal(self):
        self._remove(self.reader, self.host)
        self._join(self.reader, self.host)
        self._prune_log()
        self._say(self.writer, self.dm, "after the return")

        self.assertEqual(self._exported(), {})

    def test_after_a_guest_lost_the_last_seat_and_got_a_new_one(self):
        guest, project, chat = self._guest_chat()
        self._leave_project(guest, project)
        self._seat(guest, project)
        self._prune_log()
        self._say(self.writer, chat, "after the return")

        self.assertEqual(self._exported(chat), {})

    def test_a_report_after_the_return_goes_to_the_other_team(self):
        self._leave(self.writer, self.host)
        self._join(self.writer, self.host)
        self._prune_log()
        message = self._say(self.writer, self.dm, "rude")

        with self.settings(REPORT_AND_BLOCK_ENABLED=True):
            self.authenticate(self.reader)
            res = self.client.post(
                REPORTS,
                {"item": {"kind": "message", "messageId": message}, "reason": "harassment"},
                format="json",
            )
        self.assertEqual(res.status_code, 201, res.content[:300])

        report = ContentReport.objects.get(pk=res.json()["report"]["id"])
        self.assertEqual(report.team_id, self.second.team_id)


class DepartureTests(_LeftAtBase):
    def test_leaving_stores_the_time(self):
        before = timezone.now()

        self._leave(self.writer, self.host)

        self.assertGreaterEqual(self._left_at(), before)
        self.assertLessEqual(self._left_at(), timezone.now())

    def test_a_chat_with_yourself(self):
        mine = self._start_dm(self.host, self.writer, self.writer)

        self._leave(self.writer, self.host)

        self.assertIsNotNone(self._left_at(mine))

    def test_an_account_deletion_stores_the_time(self):
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(self.writer)

        self.assertIsNotNone(self._left_at())

    def test_a_guest_losing_the_last_seat_stores_the_time(self):
        guest, project, chat = self._guest_chat()

        self._leave_project(guest, project)

        self.assertIsNotNone(self._left_at(chat))

    def test_a_guest_with_another_seat_stores_nothing(self):
        guest, project, chat = self._guest_chat()
        self._seat(guest, self._project("LAB"))

        self._leave_project(guest, project)

        self.assertIsNone(self._left_at(chat))

    def test_a_member_leaving_a_project_stores_nothing(self):
        project = self._project("KSK")
        ProjectMembers.objects.create(team=self.host, project=project, attendee=self.writer)

        self._leave_project(self.writer, project)

        self.assertIsNone(self._left_at())

    def test_a_chat_of_another_team_is_not_touched(self):
        third = self._team("Third", self.writer, self.reader)

        self._leave(self.writer, third)

        self.assertIsNone(self._left_at())

    def test_the_earliest_time_stays(self):
        self._leave(self.writer, self.host)
        first = self._left_at()

        self._leave(self.reader, self.host)
        self._join(self.writer, self.host)
        self._leave(self.writer, self.host)

        self.assertIsNotNone(first)
        self.assertLessEqual(self._left_at(), first)

    def test_the_time_does_not_rest_on_the_ended_membership_row(self):
        self._say(self.writer, self.dm, "before")
        self._leave(self.writer, self.host)
        self._say(self.reader, self.dm, "after")
        TeamMembers.objects.filter(team=self.host, attendee=self.writer).update(
            ts_updated_at=timezone.now() + timedelta(hours=1)
        )
        self._prune_log()

        self.assertEqual(set(self._exported()), {"before"})

    def test_a_chat_moved_out_of_a_closed_team_starts_over(self):
        self._say(self.writer, self.dm, "before")
        self._leave(self.writer, self.host)
        self._say(self.reader, self.dm, "after")
        with self.captureOnCommitCallbacks(execute=True):
            for person in (self.writer, self.reader, self.boss):
                remove_team_member(self.host.team_id, person.id)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(purge_team(self.host.team_id).purged)

        self.assertIsNone(self._left_at())
        self.assertEqual(set(self._exported(team=self.second)), {"before", "after"})


class BackfillTests(_LeftAtBase):
    """What the migration reads for the chats that exist when it runs."""

    def test_a_return_that_is_only_in_the_security_log(self):
        self._say(self.writer, self.dm, "before")
        self._leave(self.writer, self.host)
        self._say(self.reader, self.dm, "away")
        self._join(self.writer, self.host)
        self._forget_what_the_chat_holds()

        _backfill()
        self._prune_log()
        self._say(self.writer, self.dm, "back again")

        self.assertEqual(set(self._exported()), {"before"})

    def test_a_guest_who_lost_the_last_seat_and_got_a_new_one(self):
        guest, project, chat = self._guest_chat()
        self._say(guest, chat, "while a guest")
        self._leave_project(guest, project)
        self._say(self.writer, chat, "without a seat")
        self._seat(guest, project)
        self._forget_what_the_chat_holds()

        _backfill()
        self._prune_log()

        self.assertEqual(set(self._exported(chat)), {"while a guest"})

    def test_a_guest_who_became_a_member_after_losing_the_last_seat(self):
        guest, project, chat = self._guest_chat()
        self._say(guest, chat, "while a guest")
        self._leave_project(guest, project)
        self._say(self.writer, chat, "without a seat")
        self._join(guest, self.host)
        self._forget_what_the_chat_holds()

        _backfill()
        self._prune_log()

        self.assertEqual(set(self._exported(chat)), {"while a guest"})

    def test_a_former_member_back_as_a_guest_who_lost_the_seat_and_got_a_new_one(self):
        former = self._person("former")
        TeamMembers.objects.create(team=self.host, attendee=former)
        TeamMembers.objects.create(team=self.second, attendee=former)
        project = self._project("KSK")
        self._leave(former, self.host)
        self._seat(former, project)
        chat = self._start_dm(self.host, self.writer, former)
        self._say(self.writer, chat, "as a guest")
        self._leave_project(former, project)
        self._say(self.writer, chat, "without a seat")
        self._seat(former, project)
        self._forget_what_the_chat_holds()

        _backfill()
        self._prune_log()

        self.assertEqual(set(self._exported(chat)), {"as a guest"})

    def test_a_guest_who_kept_another_seat(self):
        guest, project, chat = self._guest_chat()
        self._seat(guest, self._project("LAB"))
        self._leave_project(guest, project)
        self._forget_what_the_chat_holds()

        _backfill()

        self.assertIsNone(self._left_at(chat))

    def test_a_member_who_left_a_project_and_later_the_team(self):
        project = self._project("KSK")
        ProjectMembers.objects.create(team=self.host, project=project, attendee=self.writer)
        self._leave_project(self.writer, project)
        self._say(self.writer, self.dm, "still a member")
        self._leave(self.writer, self.host)
        self._forget_what_the_chat_holds()

        _backfill()
        self._prune_log()

        self.assertEqual(set(self._exported()), {"still a member"})

    def test_a_time_only_a_mark_holds_is_taken_over(self):
        self._say(self.writer, self.dm, "before")
        marked = self._say(self.writer, self.dm, "marked")
        since = timezone.now() - timedelta(minutes=5)
        mark = {"team": str(self.host.team_id), "since": since.isoformat()}
        Message.all_rows.filter(pk=marked).update(metadata={"hostAway": mark, "taskId": 7})
        stamped = Message.all_rows.get(pk=marked).ts_updated_at

        _backfill()

        self.assertEqual(self._left_at(), since)
        row = Message.all_rows.get(pk=marked)
        self.assertEqual(row.metadata, {"hostAway": mark, "taskId": 7})
        self.assertEqual(row.ts_updated_at, stamped)

    def test_a_stored_mark_is_not_part_of_what_the_chat_answers(self):
        marked = self._say(self.writer, self.dm, "marked")
        mark = {"team": str(self.host.team_id), "since": timezone.now().isoformat()}
        Message.all_rows.filter(pk=marked).update(metadata={"hostAway": mark})

        self.authenticate(self.reader)
        res = self.client.get(f"{CHANNELS}{self.dm}/messages/")

        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertNotIn(b"hostAway", res.content)

    def test_a_sender_cannot_write_a_mark(self):
        self.authenticate(self.writer)
        forged = {"hostAway": {"team": str(self.host.team_id), "since": "2000-01-01T00:00:00Z"}}
        res = self.client.post(
            f"{CHANNELS}{self.dm}/messages/",
            {
                "body": [{"type": "paragraph", "content": "hi"}],
                "body_text": "hi",
                "metadata": forged,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content[:300])

        _backfill()

        self.assertIsNone(self._left_at())

    def test_a_mark_for_another_team_gives_no_time(self):
        marked = self._say(self.writer, self.dm, "marked")
        mark = {"team": str(self.second.team_id), "since": "2000-01-01T00:00:00+00:00"}
        Message.all_rows.filter(pk=marked).update(metadata={"hostAway": mark})

        _backfill()

        self.assertIsNone(self._left_at())

    def test_it_can_run_again(self):
        self._leave(self.writer, self.host)
        self._forget_what_the_chat_holds()

        _backfill()
        first = self._left_at()
        _backfill()

        self.assertIsNotNone(first)
        self.assertEqual(self._left_at(), first)

    def test_a_chat_nobody_left_stays_empty(self):
        self._say(self.writer, self.dm, "one")
        mine = self._start_dm(self.host, self.writer, self.writer)

        _backfill()

        self.assertIsNone(self._left_at())
        self.assertIsNone(self._left_at(mine))
