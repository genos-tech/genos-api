"""Answering a join or note access request over HTTP tells the person who asked (MIP-3617).

The API writes the notice with the answer, in the words genos-sockets uses, so the notice that
service (or another client) files afterwards is the one already there.
"""

from __future__ import annotations

from unittest import mock

from origin.models.chat.unified_models import ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.project.prj_models import ProjectMembers
from origin.tests.test_approvals_recheck import (
    GM_APPROVE,
    INBOX,
    NOTE_APPROVE,
    PROJECT_APPROVE,
    TEAM_APPROVE,
    Base,
)
from origin.views.common import inbox_views, team_views
from origin.views.project import prj_views
from origin.views.utils.note_role import ROLE_VIEWER


def paragraph(*runs):
    return {
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": list(runs),
        "children": [],
    }


def approved_body(lead, name):
    return [
        paragraph(
            {"text": lead, "type": "text", "styles": {}},
            {"text": name, "type": "text", "styles": {"bold": True, "textColor": "pink"}},
        ),
        paragraph(),
    ]


def rejected_body(text):
    return [paragraph({"text": text, "type": "text", "styles": {"textColor": "red"}}), paragraph()]


class RequestNoticeBase(Base):
    def _cases(self):
        """(name, url, view module, make the request, approval body, approval optionals,
        rejection sentence)."""
        return [
            (
                "team",
                TEAM_APPROVE,
                team_views,
                self._team_request,
                approved_body("Request has been approved to join the team: ", self.team.team_name),
                {"team_name": self.team.team_name},
                "Request has been rejected to join the team.",
            ),
            (
                "project",
                PROJECT_APPROVE,
                prj_views,
                self._project_request,
                approved_body("Request has been approved to join the project: ", "Apollo"),
                {"project_id": self.project.project_id, "project_name": "Apollo"},
                "Request has been rejected to join the project.",
            ),
            (
                "group chat",
                GM_APPROVE,
                inbox_views,
                self._gm_request,
                approved_body("Request has been approved to join the GM: ", "Crew"),
                {"gm_id": str(self.gm.id), "gm_name": "Crew"},
                "Request has been rejected to join the GM.",
            ),
            (
                "note",
                NOTE_APPROVE,
                inbox_views,
                self._note_request,
                approved_body("Your request was approved — you can now view the note: ", "Plan"),
                None,
                "Your request to access the note has been declined.",
            ),
        ]

    def _notices(self, item):
        return list(InboxItems.objects.filter(item_type=0, receiver_id=item.sender_id))

    def _clear(self):
        InboxItems.objects.all().delete()


class NoticeWithTheAnswerTests(RequestNoticeBase):
    def test_an_approval_tells_the_requester(self):
        for name, url, _module, make, body, optionals, _ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()

                with mock.patch(
                    "origin.services.webpush_dispatch.schedule_push_for_inbox_item"
                ) as push:
                    res = self._approve(url, item)

                self.assertEqual(res.status_code, 201, res.data)
                self.assertIs(res.data.get("noticeSent"), True)
                (notice,) = self._notices(item)
                self.assertEqual(notice.item_body, body)
                self.assertEqual(notice.item_optionals, optionals)
                self.assertEqual(notice.sender_id, self.user.id)
                self.assertEqual(notice.team_id, self.team.team_id)
                self.assertFalse(notice.is_read)
                # One push, and it says what happened (MIP-3651).
                verb = "access" if name == "note" else "join"
                title = f"Your request to {verb} {body[0]['content'][1]['text']} was approved"
                push.assert_called_once_with(notice, title=title)

    def test_the_title_is_one_short_line(self):
        self.team.team_name = "Acme\nEurope " + "x" * 400
        self.team.save()
        item = self._team_request()
        with mock.patch("origin.services.webpush_dispatch.schedule_push_for_inbox_item") as push:
            self.assertEqual(self._approve(TEAM_APPROVE, item).status_code, 201)
        title = push.call_args.kwargs["title"]
        self.assertTrue(title.startswith("Your request to join Acme Europe xxx"), title)
        self.assertLess(len(title), 300)

    def test_a_rejection_tells_the_requester(self):
        for name, _url, _module, make, _body, _optionals, sentence in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()

                res = self._put(item, request_status="rejected", is_read=True)

                self.assertEqual(res.status_code, 200, res.data)
                self.assertIs(res.data.get("noticeSent"), True)
                (notice,) = self._notices(item)
                self.assertEqual(notice.item_body, rejected_body(sentence))
                self.assertIsNone(notice.item_optionals)
                self.assertEqual(notice.sender_id, self.user.id)

    def test_marking_a_request_read_tells_nobody(self):
        item = self._team_request()

        res = self._put(item, is_read=True)

        self.assertNotIn("noticeSent", res.data)
        self.assertEqual(self._notices(item), [])

    def test_an_approval_for_someone_already_in_tells_them_once(self):
        def join_team():
            TeamMembers.objects.create(team=self.team, attendee=self.newcomer)

        def join_project():
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)

        for name, url, make, join in (
            ("team", TEAM_APPROVE, self._team_request, join_team),
            ("project", PROJECT_APPROVE, self._project_request, join_project),
        ):
            with self.subTest(name):
                self._clear()
                item = make()
                join()

                self._approve(url, item)
                self._approve(url, item)

                self.assertEqual(len(self._notices(item)), 1)

    def test_a_notice_that_cannot_be_written_leaves_the_request_open(self):
        for name, url, _module, make, *_ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()

                with mock.patch(
                    "origin.services.request_notices.InboxItems.objects.create",
                    side_effect=RuntimeError("no notice"),
                ):
                    with self.assertRaises(RuntimeError):
                        self._approve(url, item)

                self.assertEqual(self._status(item), "pending")


class RepeatedApprovalTests(RequestNoticeBase):
    def test_the_same_approval_again_is_answered_the_same_way(self):
        for name, url, _module, make, *_ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()
                first = self._approve(url, item)

                again = self._approve(url, item)

                self.assertEqual(again.status_code, 201, again.data)
                self.assertIs(again.data.get("answeredNow"), False)
                self.assertIs(again.data.get("noticeSent"), True)
                self.assertEqual(str(again.data["attendee"]), str(item.sender_id))
                self.assertNotIn("answeredNow", first.data)
                self.assertEqual(len(self._notices(item)), 1)

    def test_the_repeat_carries_what_the_first_answer_named(self):
        keys = {
            "team": ("teamName",),
            "project": ("project", "projectName"),
            "group chat": ("gmName", "gmId"),
            "note": ("noteTitle", "noteType", "noteId"),
        }
        for name, url, _module, make, *_ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()
                first = self._approve(url, item)

                again = self._approve(url, item)

                for key in keys[name]:
                    self.assertEqual(again.data[key], first.data[key], key)

    def test_an_approval_that_lost_the_race_to_the_same_answer_says_so(self):
        grants = {
            "team": lambda: TeamMembers.objects.create(team=self.team, attendee=self.newcomer),
            "project": lambda: ProjectMembers.objects.create(
                team=self.team, project=self.project, attendee=self.user2
            ),
            "group chat": lambda: ChannelMember.objects.create(channel=self.gm, user=self.user2),
            "note": lambda: NoteFolderPermission.objects.create(
                team=self.team, folder=self.folder, user=self.user2, role_id=ROLE_VIEWER
            ),
        }
        for name, url, module, make, *_ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()
                first_check = module.is_still_open
                grant = grants[name]

                def approved_meanwhile(row, first_check=first_check, grant=grant, row_=item):
                    was_open = first_check(row)
                    if was_open:  # the other call: it grants and closes the request
                        grant()
                        InboxItems.objects.filter(pk=row_.pk).update(request_status="approved")
                    return was_open

                with mock.patch.object(module, "is_still_open", side_effect=approved_meanwhile):
                    res = self._approve(url, item)

                self.assertEqual(res.status_code, 201, res.data)
                self.assertIs(res.data.get("answeredNow"), False)
                self.assertEqual(self._notices(item), [])

    def test_approving_a_rejected_request_stays_a_conflict(self):
        for name, url, _module, make, *_ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()
                self._put(item, request_status="rejected")

                res = self._approve(url, item)

                self.assertEqual(res.status_code, 409, res.data)
                self.assertEqual(len(self._notices(item)), 1)

    def test_an_approval_whose_access_was_since_removed_stays_a_conflict(self):
        removals = {
            "team": lambda: TeamMembers.objects.filter(attendee=self.newcomer).update(
                is_deleted=True
            ),
            "project": lambda: ProjectMembers.objects.filter(attendee=self.user2).delete(),
            "group chat": lambda: ChannelMember.objects.filter(user=self.user2).delete(),
            "note": lambda: NoteFolderPermission.objects.filter(user=self.user2).delete(),
        }
        for name, url, _module, make, *_ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()
                self._approve(url, item)
                removals[name]()

                res = self._approve(url, item)

                self.assertEqual(res.status_code, 409, res.data)
                removals[name]()

    def test_somebody_the_request_was_not_sent_to_gets_a_conflict(self):
        item = self._gm_request()
        self._approve(GM_APPROVE, item)
        InboxItems.objects.filter(pk=item.pk).update(receiver=self.newcomer)

        res = self._approve(GM_APPROVE, item)

        self.assertEqual(res.status_code, 409, res.data)


class NoticeFiledAgainTests(RequestNoticeBase):
    """What genos-sockets, or another client, sends after the answer."""

    def _file(self, item, body, optionals):
        self.authenticate(self.user)
        return self.client.post(
            INBOX,
            {
                "team_id": str(self.team.team_id),
                "receiver_id": str(item.sender_id),
                "item_body": body,
                "item_type": 0,
                "item_optionals": optionals,
            },
            format="json",
        )

    def test_it_is_the_notice_already_there(self):
        for name, url, _module, make, body, optionals, _ in self._cases():
            with self.subTest(name):
                self._clear()
                item = make()
                self._approve(url, item)
                (notice,) = self._notices(item)
                InboxItems.objects.filter(pk=notice.pk).update(is_read=True)

                res = self._file(item, body, optionals)

                self.assertEqual(res.status_code, 201, res.data)
                self.assertIs(res.data["alreadyExist"], True)
                self.assertEqual(res.data["data"]["itemId"], notice.item_id)
                self.assertEqual(res.data["data"]["itemBody"], body)
                self.assertEqual(res.data["data"]["itemOptionals"], optionals)
                self.assertIsNotNone(res.data["data"]["tsSent"])
                self.assertIs(res.data["data"]["isRead"], False)
                self.assertEqual(len(self._notices(item)), 1)

    def test_the_note_request_url_still_answers_a_stranger_with_not_found(self):
        item = self._note_request()
        self._approve(NOTE_APPROVE, item)
        self.authenticate(self.user2)

        res = self.client.post(NOTE_APPROVE, {"item_id": item.item_id}, format="json")

        self.assertEqual(res.status_code, 404, res.data)
