"""A change to what an Inbox card shows reaches the open app (MIP-3439).

The app syncs the Inbox by `ts_updated_at` and is told to by `inbox.changed`. `QuerySet.update()`
runs neither, so a notice retired that way stayed unread in the app, and counted, while the server
held it as read. Also: answering a team ownership claim reads it, and the service that files
reminders can send the live signal.
"""

import ast
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import ExternalGrant, TeamMaster
from origin.services import realtime_push
from origin.services.cross_team_notices import ITEM_TYPE_EXTERNAL_SHARE, ITEM_TYPE_TEAM_CONNECTION
from origin.services.external_grants import offer_grant, revoke_grant
from origin.services.inbox_rows import update_inbox_rows
from origin.services.member_roles import EDITOR
from origin.services.pr_needs_you import KIND_CI_FAILING, resolve_items
from origin.services.team_connection import revoke_connection
from origin.tests.cross_team_fixtures import CrossTeamTestCase

from .test_base import BaseAPITestCase
from .test_railway_schedule_tick_env import RAILWAY_TS, _env_names
from .test_team_ownership_claim import FINALIZE_URL, RESPOND_URL, ClaimTestCase

ORIGIN = Path(__file__).resolve().parents[1]
PR_URL = "https://github.com/acme/app/pull/1"


class BulkChangeTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        patcher = mock.patch.object(realtime_push, "push_inbox_changed")
        self.push = patcher.start()
        self.addCleanup(patcher.stop)

    def row(self, receiver=None, **kw):
        kw.setdefault("item_body", {"title": "t", "text": "x"})
        item = InboxItems.objects.create(
            team=self.team,
            sender=self.user2,
            receiver=receiver or self.user,
            item_type=0,
            **kw,
        )
        self.push.reset_mock()
        return item

    def test_moves_the_clock_and_tells_each_receiver_once(self):
        mine = [self.row(), self.row()]
        theirs = self.row(receiver=self.user2)
        before = timezone.now()

        updated = update_inbox_rows(
            InboxItems.objects.filter(item_id__in=[r.item_id for r in [*mine, theirs]]),
            is_read=True,
        )

        self.assertEqual(updated, 3)
        for item in [*mine, theirs]:
            item.refresh_from_db()
            self.assertTrue(item.is_read)
            self.assertGreater(item.ts_updated_at, before)
        self.assertCountEqual(
            [c.args for c in self.push.call_args_list],
            [(self.user.id, self.team.team_id), (self.user2.id, self.team.team_id)],
        )

    def test_says_nothing_when_nothing_matched(self):
        self.assertEqual(update_inbox_rows(InboxItems.objects.filter(item_id=-1), is_read=True), 0)
        self.push.assert_not_called()

    def test_a_retired_pr_notice_is_in_the_next_delta_sync(self):
        item = self.row(item_optionals={"kind": KIND_CI_FAILING, "pr_url": PR_URL})
        since = timezone.now().isoformat()

        self.assertEqual(resolve_items(PR_URL, [KIND_CI_FAILING]), 1)

        resp = self.client.get(
            "/api/v2/inbox/", {"team_id": str(self.team.team_id), "since": since}
        )
        self.assertEqual(
            [(i["itemId"], i["isRead"]) for i in resp.json()["data"]["items"]],
            [(item.item_id, True)],
        )
        self.push.assert_called_once_with(self.user.id, self.team.team_id)


class AnsweredClaimIsReadTests(ClaimTestCase):
    def test_approving_and_rejecting_both_read_the_claim(self):
        for decision in ("reject", "approve"):
            with self.subTest(decision=decision):
                InboxItems.objects.all().delete()
                item_id = self.file_claim().json()["itemId"]

                resp = self.as_(self.owner).post(
                    RESPOND_URL, {"item_id": item_id, "decision": decision}, format="json"
                )

                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertTrue(InboxItems.objects.get(item_id=item_id).is_read)

    def test_finalizing_an_unanswered_claim_reads_it(self):
        item_id = self.file_claim().json()["itemId"]
        self.expire(item_id)

        resp = self.as_(self.editor).post(FINALIZE_URL, {"item_id": item_id}, format="json")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(InboxItems.objects.get(item_id=item_id).is_read)

    def test_a_claim_overtaken_by_a_transfer_is_read_too(self):
        item_id = self.file_claim().json()["itemId"]
        self.expire(item_id)
        TeamMaster.objects.filter(team_id=self.team.team_id).update(owner_id=self.viewer.id)

        resp = self.as_(self.editor).post(FINALIZE_URL, {"item_id": item_id}, format="json")

        self.assertEqual(resp.status_code, 409, resp.content)
        item = InboxItems.objects.get(item_id=item_id)
        self.assertEqual((item.request_status, item.is_read), ("rejected", True))


class NoBulkChangeSkipsTheClockTests(SimpleTestCase):
    def test_a_bulk_change_of_read_state_or_status_moves_the_clock_and_says_so(self):
        offenders = []
        for path in sorted(ORIGIN.rglob("*.py")):
            if {"tests", "migrations", "evals"} & set(path.relative_to(ORIGIN).parts):
                continue
            source = path.read_text()
            if "InboxItems" not in source:
                continue
            for function in ast.walk(ast.parse(source)):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                pushes = "push_inbox_changed" in ast.get_source_segment(source, function)
                for node in ast.walk(function):
                    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                        continue
                    names = {k.arg for k in node.keywords}
                    if (
                        node.func.attr == "update"
                        and names & {"is_read", "request_status"}
                        and not ("ts_updated_at" in names and pushes)
                    ):
                        offenders.append(f"{path.relative_to(ORIGIN)}:{node.lineno}")
        self.assertEqual(
            offenders, [], "use origin.services.inbox_rows.update_inbox_rows for these"
        )


class ReminderServiceCanSendTheLiveSignalTests(SimpleTestCase):
    def test_the_services_that_file_inbox_rows_declare_the_two_settings(self):
        source = RAILWAY_TS.read_text()
        for service in ("reminder-tick", "schedule-tick"):
            with self.subTest(service=service):
                self.assertLessEqual(
                    {"SOCKETS_INTERNAL_URL", "SOCKETS_INTERNAL_SECRET"},
                    _env_names(source, service),
                )


class WithdrawnRequestTests(CrossTeamTestCase):
    """A request about something withdrawn before anyone answered stops waiting, so it stops
    counting."""

    def offer(self):
        self.connect_a_and_b()
        return offer_grant(
            owner_team_id=self.team_a.team_id,
            guest_team_id=self.team_b.team_id,
            object_type=ExternalGrant.ObjectType.PROJECT,
            object_id=self.project.project_id,
            role_ceiling=EDITOR,
            actor=self.a_owner,
        )

    def offer_row(self, grant):
        return InboxItems.objects.get(
            item_type=ITEM_TYPE_EXTERNAL_SHARE, item_optionals__grant_id=str(grant.id)
        )

    def assert_closed(self, row):
        row.refresh_from_db()
        self.assertEqual((row.request_status, row.is_read), ("rejected", True))

    def test_withdrawing_a_share_offer_closes_the_request(self):
        grant = self.offer()
        row = self.offer_row(grant)
        self.assertEqual(row.request_status, "pending")

        with mock.patch.object(realtime_push, "push_inbox_changed") as push:
            revoke_grant(grant, self.a_owner)

        self.assert_closed(row)
        push.assert_called_once_with(row.receiver_id, row.team_id)

    def test_withdrawing_a_share_leaves_an_answered_request_as_it_was(self):
        grant = self.offer()
        row = self.offer_row(grant)
        update_inbox_rows(InboxItems.objects.filter(item_id=row.item_id), request_status="approved")

        revoke_grant(grant, self.a_owner)

        row.refresh_from_db()
        self.assertEqual(row.request_status, "approved")

    def test_ending_a_connection_closes_the_share_requests_inside_it(self):
        grant = self.offer()
        row = self.offer_row(grant)

        revoke_connection(grant.connection, self.a_owner)

        self.assert_closed(row)

    def test_withdrawing_a_connection_request_closes_it(self):
        self.authenticate(self.a_owner)
        res = self.client.post(
            "/api/v2/team/connection/",
            {"team_id": str(self.team_a.team_id), "target_team_id": str(self.team_b.team_id)},
            format="json",
        )
        self.assertLess(res.status_code, 300, res.data)
        row = InboxItems.objects.get(item_type=ITEM_TYPE_TEAM_CONNECTION, receiver=self.b_owner)
        self.assertEqual(row.request_status, "pending")

        res = self.client.post(
            "/api/v2/team/connection/revoke/",
            {"connection_id": row.item_optionals["connection_id"]},
            format="json",
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assert_closed(row)
