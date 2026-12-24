"""What a direct chat's first team gets after one of the two has left it (MIP-3738).

`writer` and `reader` are both on two teams: `host`, where their direct chat is started, and
`second`. Once either of them has left `host`, what is written in the chat from then on is not in
`host`'s data export, and a report of it is answered elsewhere. A chat nobody left is as before.
"""

import json
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from origin.models.chat.unified_models import (
    ChannelKind,
    Message,
    MessageAttachment,
    ReadCursor,
)
from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportAudience,
)
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import (
    ExternalGrant,
    ShareStatus,
    TeamConnection,
    TeamMembers,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import tombstone_prune
from origin.services.account_deletion import delete_account
from origin.services.team_connection import normalize_team_pair
from origin.services.team_export import export_team
from origin.services.team_membership import add_project_guest, add_team_member
from origin.tests.test_kept_direct_chats import CHANNELS, _Base

MESSAGES = "/api/v3/messages/"
REPORTS = "/api/v3/reports/"
LEAVE_PROJECT = "/api/v2/project/leave/"


def _lines(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x]


class _HostBase(_Base):
    def _export(self, team=None):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        manifest = export_team((team or self.host).team_id, out)
        return out, manifest

    def _exported(self, channel_id=None, team=None):
        """`{text: message row}` of one chat in the team's export."""
        out, _ = self._export(team)
        return {
            row["text"]: row
            for row in _lines(out / "messages.jsonl")
            if row["channel_id"] == str(channel_id or self.dm)
        }

    def _join(self, person, team):
        with self.captureOnCommitCallbacks(execute=True):
            add_team_member(team.team_id, person.id)

    def _edit(self, person, message_id, text):
        self.authenticate(person)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.patch(
                f"{MESSAGES}{message_id}/",
                {"body": [{"type": "paragraph", "content": text}], "body_text": text},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content[:300])

    def _delete(self, person, message_id):
        self.authenticate(person)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.delete(f"{MESSAGES}{message_id}/")
        self.assertIn(res.status_code, (200, 204), res.content[:300])

    def _attach(self, person, message_id, name):
        self.authenticate(person)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                f"{MESSAGES}{message_id}/attachments/",
                {"file": SimpleUploadedFile(name, b"words in a file", "text/plain")},
                format="multipart",
            )
        self.assertEqual(res.status_code, 201, res.content[:300])

    def _prune_log(self):
        """The security log after its retention has passed."""
        SecurityEvent.objects.prune(timezone.now() + timedelta(days=1))


class ExportTests(_HostBase):
    def test_a_chat_nobody_left_is_exported_whole(self):
        first = self._say(self.writer, self.dm, "one")
        self._say(self.reader, self.dm, "two")
        self._attach(self.writer, first, "one.txt")
        self._edit(self.writer, first, "one, edited")

        rows = self._exported()

        self.assertEqual(set(rows), {"one, edited", "two"})
        self.assertEqual([a["name"] for a in rows["one, edited"]["attachments"]], ["one.txt"])

    def test_nothing_written_after_somebody_left_is_exported(self):
        self._say(self.writer, self.dm, "before, writer")
        self._say(self.reader, self.dm, "before, reader")
        self._leave(self.writer, self.host)
        self._say(self.writer, self.dm, "after, from the leaver")
        self._say(self.reader, self.dm, "after, from the one who stayed")

        rows = self._exported()

        self.assertEqual(set(rows), {"before, writer", "before, reader"})

    def test_the_manifest_counts_what_was_written_out(self):
        self._say(self.writer, self.dm, "before")
        self._leave(self.writer, self.host)
        late = self._say(self.reader, self.dm, "after")
        self._attach(self.reader, late, "late.txt")

        out, manifest = self._export()

        self.assertEqual(manifest["counts"]["messages"], len(_lines(out / "messages.jsonl")))
        self.assertEqual(manifest["counts"].get("files", 0), 0)
        self.assertEqual(list((out / "files").rglob("late.txt")), [])
        self.assertIn(self.dm, [c["channel_id"] for c in _lines(out / "channels.jsonl")])

    def test_after_a_removal(self):
        self._say(self.writer, self.dm, "before")
        self._remove(self.reader, self.host)
        self._say(self.writer, self.dm, "after")

        self.assertEqual(set(self._exported()), {"before"})

    def test_after_an_account_deletion(self):
        self._say(self.writer, self.dm, "before")
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(self.writer)
        self._say(self.reader, self.dm, "after")

        self.assertEqual(set(self._exported()), {"before"})

    def test_after_both_left_the_first_departure_counts(self):
        self._say(self.writer, self.dm, "before")
        self._leave(self.writer, self.host)
        self._say(self.reader, self.dm, "between")
        self._leave(self.reader, self.host)
        self._say(self.writer, self.dm, "after")

        self.assertEqual(set(self._exported()), {"before"})

    def test_a_chat_with_yourself(self):
        mine = self._start_dm(self.host, self.writer, self.writer)
        self._say(self.writer, mine, "before")
        self._leave(self.writer, self.host)
        self._say(self.writer, mine, "after")

        self.assertEqual(set(self._exported(mine)), {"before"})

    def test_a_message_changed_after_the_departure_is_left_out(self):
        edited = self._say(self.writer, self.dm, "to be edited")
        deleted = self._say(self.writer, self.dm, "to be deleted")
        self._say(self.writer, self.dm, "left alone")
        self._leave(self.writer, self.host)
        self._edit(self.writer, edited, "new words")
        self._delete(self.writer, deleted)

        out, _ = self._export()
        ids = {row["message_id"] for row in _lines(out / "messages.jsonl")}

        self.assertNotIn(edited, ids)
        self.assertNotIn(deleted, ids)
        self.assertEqual(set(self._exported()), {"left alone"})

    def test_a_file_added_after_the_departure_is_left_out(self):
        message = self._say(self.writer, self.dm, "with files")
        self._attach(self.writer, message, "early.txt")
        self._leave(self.writer, self.host)
        self._attach(self.writer, message, "late.txt")

        rows = self._exported()

        self.assertEqual([a["name"] for a in rows["with files"]["attachments"]], ["early.txt"])

    def test_a_departure_before_the_chat_was_started_does_not_count(self):
        third = self._team("Third", self.writer, self.reader)
        self._leave(self.writer, third)
        self._join(self.writer, third)
        other = self._person("newcomer")
        TeamMembers.objects.create(team=third, attendee=other)
        chat = self._start_dm(third, self.writer, other)
        self._say(self.writer, chat, "hello")

        self.assertEqual(set(self._exported(chat, third)), {"hello"})

    def test_leaving_a_project_of_the_team_is_not_leaving_the_team(self):
        project = ProjectMaster.objects.create(
            team=self.host,
            project_name="Kiosk",
            code="KSK",
            owner=self.boss,
            project_system_user=self.boss,
        )
        ProjectMembers.objects.create(team=self.host, project=project, attendee=self.writer)
        self.authenticate(self.writer)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                LEAVE_PROJECT,
                {
                    "team_id": str(self.host.team_id),
                    "project_id": project.project_id,
                    "attendee_id": str(self.writer.id),
                },
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content[:300])
        self._say(self.writer, self.dm, "still in the team")

        self.assertEqual(set(self._exported()), {"still in the team"})

    def test_a_group_chat_is_not_affected(self):
        self.authenticate(self.boss)
        res = self.client.post(
            CHANNELS,
            {
                "kind": ChannelKind.GM,
                "team_id": str(self.host.team_id),
                "title": "Room",
                "member_user_ids": [str(self.writer.id), str(self.reader.id)],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content[:300])
        room = res.json()["channel"]["id"]
        self._say(self.writer, room, "before")
        self._leave(self.writer, self.host)
        self._say(self.reader, room, "after")

        self.assertEqual(set(self._exported(room)), {"before", "after"})


class ReturnTests(_HostBase):
    """Somebody who joins the first team again."""

    def setUp(self):
        super().setUp()
        self.early = self._say(self.writer, self.dm, "before")
        self.edited = self._say(self.writer, self.dm, "to be edited")
        self._leave(self.writer, self.host)
        self._say(self.writer, self.dm, "away, from the leaver")
        self._say(self.reader, self.dm, "away, from the one who stayed")
        self._edit(self.writer, self.edited, "edited while away")
        self._attach(self.writer, self.early, "away.txt")
        self._join(self.writer, self.host)
        self._say(self.writer, self.dm, "back again")

    def _check(self):
        rows = self._exported()
        self.assertEqual(set(rows), {"before"})
        self.assertEqual(rows["before"]["attachments"], [])

    def test_the_export_stops_at_the_first_departure(self):
        self._check()

    def test_it_still_does_after_the_security_log_is_pruned(self):
        self._prune_log()
        self.assertFalse(SecurityEvent.objects.exists())

        self._check()

    def test_and_after_a_deletion_of_what_was_written_while_away(self):
        self._prune_log()
        away = Message.objects.get(body_text="away, from the leaver")
        self._delete(self.writer, str(away.pk))

        self._check()

    def test_and_after_the_tombstones_are_pruned(self):
        self._prune_log()
        marked = list(Message.objects.filter(channel_id=self.dm, metadata__has_key="hostAway"))
        for message in marked:
            self._delete(message.sender, str(message.pk))
        self._say(self.reader, self.dm, "later")
        # Neither of these holds a row back once it is gone.
        ReadCursor.objects.filter(channel_id=self.dm).update(last_read_message=None)
        MessageAttachment.all_rows.filter(message__channel_id=self.dm).delete()
        tombstone_prune.prune(apply=True, now=timezone.now() + timedelta(days=3650))

        self.assertNotIn("later", self._exported())

    def test_an_edit_from_a_copy_kept_earlier_keeps_the_mark(self):
        marked = Message.objects.get(body_text="away, from the leaver")
        copy = {
            "body": marked.body,
            "body_text": marked.body_text,
            "metadata": {},
            "edited_at": timezone.now().isoformat(),
            "mentions": [],
        }
        Message.objects.filter(pk=marked.pk).update(undelivered={"text": copy})
        self._edit(self.writer, str(marked.pk), "rewritten")
        marked.refresh_from_db()

        self.assertIn("hostAway", marked.metadata)

    def test_the_mark_does_not_rest_on_a_message_nobody_else_has(self):
        chat = self._start_dm(self.host, self.writer, self.boss)
        self._say(self.writer, chat, "delivered")
        held = self._say(self.writer, chat, "held")
        Message.all_rows.filter(pk=held).update(withheld=True)
        self._leave(self.writer, self.host)
        self._join(self.writer, self.host)

        self.assertTrue(
            Message.objects.filter(channel_id=chat, metadata__has_key="hostAway").exists()
        )

    def test_a_return_that_left_no_mark_is_read_from_the_security_log(self):
        for message in Message.objects.filter(channel_id=self.dm):
            Message.objects.filter(pk=message.pk).update(metadata={})

        self._check()

    def test_a_second_departure_keeps_the_first_one(self):
        self._prune_log()
        self._leave(self.writer, self.host)
        self._say(self.reader, self.dm, "away again")
        self._join(self.writer, self.host)

        self._check()

    def test_the_mark_is_not_part_of_what_the_chat_answers(self):
        self.authenticate(self.reader)
        res = self.client.get(f"{CHANNELS}{self.dm}/messages/")

        messages = res.json()["data"]["messages"]
        keys = {k for m in messages for k in (m["metadata"] or {})}

        self.assertEqual(len(messages), 5)
        self.assertEqual(keys, set())

    def test_nor_of_what_a_deleted_message_answers(self):
        away = Message.objects.get(body_text="away, from the leaver")
        self._delete(self.writer, str(away.pk))
        self.authenticate(self.reader)
        res = self.client.get(f"{CHANNELS}{self.dm}/messages/?since=2000-01-01T00:00:00Z")

        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertNotIn(b"hostAway", res.content)


class OutsiderTests(_HostBase):
    """A direct chat with somebody from a connected team, who was never on the first team."""

    def setUp(self):
        super().setUp()
        self.outsider = self._person("outsider")
        self.partner = self._team("Partner", self.outsider)
        lo, hi = normalize_team_pair(self.partner.team_id, self.host.team_id)
        connection = TeamConnection.objects.create(
            team_lo_id=lo,
            team_hi_id=hi,
            requested_by_team=self.host,
            status=ShareStatus.ACTIVE,
        )
        ExternalGrant.objects.create(
            connection=connection,
            owner_team=self.host,
            guest_team=self.partner,
            object_type=ExternalGrant.ObjectType.CHANNEL,
            object_id="shared",
            status=ShareStatus.ACTIVE,
        )
        self.chat = self._start_dm(self.host, self.writer, self.outsider)
        self._say(self.writer, self.chat, "from the member")
        self._say(self.outsider, self.chat, "from outside")

    def test_a_chat_nobody_left_is_unchanged(self):
        self.assertEqual(set(self._exported(self.chat)), {"from the member", "from outside"})

    def test_joining_the_first_team_later_cuts_nothing(self):
        self._join(self.outsider, self.host)
        self._say(self.outsider, self.chat, "as a member")

        self.assertEqual(
            set(self._exported(self.chat)), {"from the member", "from outside", "as a member"}
        )

    def test_the_member_leaving_still_cuts(self):
        self._leave(self.writer, self.host)
        self._say(self.outsider, self.chat, "after")

        self.assertEqual(set(self._exported(self.chat)), {"from the member", "from outside"})


class MarkTests(_HostBase):
    def test_a_sender_cannot_set_the_mark(self):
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

        self.assertEqual(set(self._exported()), {"hi"})


class GuestTests(_HostBase):
    """A guest of the first team, on a project seat."""

    def setUp(self):
        super().setUp()
        self.guest = self._person("guest")
        TeamMembers.objects.create(team=self.second, attendee=self.guest)
        self.project = ProjectMaster.objects.create(
            team=self.host,
            project_name="Kiosk",
            code="KSK",
            owner=self.boss,
            project_system_user=self.boss,
        )
        with self.captureOnCommitCallbacks(execute=True):
            add_project_guest(self.host.team_id, self.project.project_id, self.guest.id)
        self.chat = self._start_dm(self.host, self.writer, self.guest)
        self._say(self.guest, self.chat, "while a guest")

    def test_a_guest_who_still_has_a_seat_changes_nothing(self):
        self._say(self.writer, self.chat, "still a guest")

        self.assertEqual(set(self._exported(self.chat)), {"while a guest", "still a guest"})

    def _end_seat(self, person):
        self.authenticate(person)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                LEAVE_PROJECT,
                {
                    "team_id": str(self.host.team_id),
                    "project_id": self.project.project_id,
                    "attendee_id": str(person.id),
                },
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content[:300])

    def test_after_the_last_seat_ends(self):
        self._end_seat(self.guest)
        self._say(self.writer, self.chat, "after the seat")

        self.assertEqual(set(self._exported(self.chat)), {"while a guest"})

    def test_when_the_time_the_seat_ended_is_not_known_nothing_is_exported(self):
        with self.captureOnCommitCallbacks(execute=True):
            ProjectMembers.objects.filter(attendee=self.guest).delete()
        self._say(self.writer, self.chat, "after the seat")

        self.assertEqual(self._exported(self.chat), {})

    def test_a_member_back_as_a_guest_is_read_from_the_ended_row(self):
        member = self._person("former")
        TeamMembers.objects.create(team=self.host, attendee=member)
        TeamMembers.objects.create(team=self.second, attendee=member)
        chat = self._start_dm(self.host, self.writer, member)
        self._say(self.writer, chat, "while a member")
        self._leave(member, self.host)
        self._say(self.writer, chat, "after leaving")
        with self.captureOnCommitCallbacks(execute=True):
            add_project_guest(self.host.team_id, self.project.project_id, member.id)
        SecurityEvent.objects.prune(timezone.now() + timedelta(days=1))
        Message.objects.filter(channel_id=chat).update(metadata={})

        self.assertEqual(set(self._exported(chat)), {"while a member"})

    def test_a_former_member_who_came_back_as_a_guest_and_left_again(self):
        former = self._person("former")
        TeamMembers.objects.create(team=self.host, attendee=former)
        TeamMembers.objects.create(team=self.second, attendee=former)
        self._leave(former, self.host)
        with self.captureOnCommitCallbacks(execute=True):
            add_project_guest(self.host.team_id, self.project.project_id, former.id)
        chat = self._start_dm(self.host, self.writer, former)
        self._say(self.writer, chat, "as a guest")
        self._end_seat(former)
        self._say(self.writer, chat, "after the seat")

        self.assertEqual(set(self._exported(chat)), {"as a guest"})

    def test_a_new_seat_does_not_bring_back_what_was_written_without_one(self):
        with self.captureOnCommitCallbacks(execute=True):
            ProjectMembers.objects.filter(attendee=self.guest).delete()
        self._say(self.writer, self.chat, "without a seat")
        with self.captureOnCommitCallbacks(execute=True):
            add_project_guest(self.host.team_id, self.project.project_id, self.guest.id)
        self._say(self.writer, self.chat, "seated again")

        self.assertEqual(self._exported(self.chat), {})


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class ReportTests(_HostBase):
    def _report(self, reporter, item):
        self.authenticate(reporter)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(REPORTS, {"item": item, "reason": "harassment"}, format="json")
        self.assertEqual(res.status_code, 201, res.content[:300])
        return ContentReport.objects.get(pk=res.json()["report"]["id"])

    def _report_message(self, reporter, message_id):
        return self._report(reporter, {"kind": "message", "messageId": message_id})

    def _assert_team(self, report, team):
        self.assertEqual(report.team_id, team.team_id)
        self.assertEqual(report.audience, ReportAudience.TEAM)

    def test_a_chat_nobody_left_is_reported_to_its_team(self):
        message = self._say(self.writer, self.dm, "rude")

        self._assert_team(self._report_message(self.reader, message), self.host)

    def test_a_message_from_before_reported_by_the_one_who_stayed(self):
        message = self._say(self.writer, self.dm, "rude")
        self._leave(self.writer, self.host)

        self._assert_team(self._report_message(self.reader, message), self.host)

    def test_a_message_written_after_a_departure(self):
        self._leave(self.writer, self.host)
        message = self._say(self.writer, self.dm, "rude")

        self._assert_team(self._report_message(self.reader, message), self.second)

    def test_a_report_by_somebody_who_left(self):
        message = self._say(self.reader, self.dm, "rude")
        self._leave(self.writer, self.host)

        self._assert_team(self._report_message(self.writer, message), self.second)

    def test_a_message_edited_after_a_departure(self):
        message = self._say(self.writer, self.dm, "fine")
        self._leave(self.writer, self.host)
        self._edit(self.writer, message, "rude")

        self._assert_team(self._report_message(self.reader, message), self.second)

    def test_a_message_given_a_file_after_a_departure(self):
        message = self._say(self.writer, self.dm, "fine")
        self._leave(self.writer, self.host)
        self._attach(self.writer, message, "rude.txt")

        report = self._report_message(self.reader, message)

        self._assert_team(report, self.second)
        copy = json.loads(ContentReportText.objects.get(report=report).item_copy)
        self.assertEqual([f["name"] for f in copy["files"]], ["rude.txt"])

    def test_a_message_written_while_somebody_was_away(self):
        self._leave(self.writer, self.host)
        message = self._say(self.writer, self.dm, "rude")
        self._join(self.writer, self.host)

        self._assert_team(self._report_message(self.reader, message), self.second)

    def test_no_shared_team_but_the_first_goes_to_support(self):
        self._leave(self.writer, self.host)
        message = self._say(self.writer, self.dm, "rude")
        self._join(self.writer, self.host)
        self._leave(self.writer, self.second)

        report = self._report_message(self.reader, message)

        self.assertIsNone(report.team_id)
        self.assertEqual(report.audience, ReportAudience.SUPPORT)

    def test_the_other_team_can_delete_what_it_was_asked_about(self):
        self._leave(self.writer, self.host)
        message = self._say(self.writer, self.dm, "rude")
        report = self._report_message(self.reader, message)

        self.authenticate(self.boss)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"{REPORTS}{report.pk}/delete-item/", {}, format="json")

        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertIsNotNone(Message.all_rows.get(pk=message).deleted_at)

    def test_support_can_delete_what_no_team_was_asked_about(self):
        self._leave(self.writer, self.host)
        message = self._say(self.writer, self.dm, "rude")
        self._join(self.writer, self.host)
        self._leave(self.writer, self.second)
        report = self._report_message(self.reader, message)
        staff = self._person("staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])

        self.authenticate(staff)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"{REPORTS}{report.pk}/delete-item/", {}, format="json")

        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertIsNotNone(Message.all_rows.get(pk=message).deleted_at)

    def test_a_person_reported_by_somebody_who_left(self):
        self._say(self.reader, self.dm, "rude")
        self._leave(self.writer, self.host)

        report = self._report(
            self.writer,
            {"kind": "person", "teamId": str(self.host.team_id), "userId": str(self.reader.id)},
        )

        self._assert_team(report, self.second)

    def test_a_person_reported_by_somebody_still_there(self):
        self._say(self.writer, self.dm, "rude")

        report = self._report(
            self.reader,
            {"kind": "person", "teamId": str(self.host.team_id), "userId": str(self.writer.id)},
        )

        self._assert_team(report, self.host)


class AttachmentRowTests(_HostBase):
    """A file row written without the endpoint is read by the same rule."""

    def test_a_file_row_made_after_the_departure(self):
        message = self._say(self.writer, self.dm, "with a file")
        self._leave(self.writer, self.host)
        MessageAttachment.objects.create(
            message_id=message,
            uploader=self.writer,
            file=ContentFile(b"x", name="row.txt"),
            original_name="row.txt",
        )

        self.assertEqual(self._exported()["with a file"]["attachments"], [])
