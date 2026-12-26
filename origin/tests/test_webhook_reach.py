"""A webhook sends what its maker may see, while they manage the team (MIP-3805)."""

from unittest import mock

from django.core import mail
from django.test import SimpleTestCase

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.common.webhook_models import (
    EVENT_MESSAGE_CREATED,
    EVENT_TASK_COMMENT_CREATED,
    EVENT_TASK_CREATED,
    WebhookDelivery,
    WebhookEndpoint,
    generate_secret,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import credential_alert, webhook_pause_alert
from origin.services.member_roles import EDITOR, VIEWER
from origin.services.team_membership import remove_team_member
from origin.services.webhook_enqueue import enqueue_event
from origin.tests.test_base import BaseAPITestCase


class ReachBase(BaseAPITestCase):
    """`self.user` owns the team; `self.user2` is an editor and makes the webhooks."""

    def setUp(self):
        super().setUp()
        spawn = mock.patch.object(credential_alert, "_spawn", lambda job: job())
        spawn.start()
        self.addCleanup(spawn.stop)
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(member_role=EDITOR)
        self.open = self.project("Open", self.user2)
        self.closed = self.project("Closed")
        mail.outbox = []

    def project(self, name, *members):
        project = ProjectMaster.objects.create(team=self.team, project_name=name, owner=self.user)
        for person in members:
            ProjectMembers.objects.get_or_create(team=self.team, project=project, attendee=person)
        return project

    def endpoint(self, *events, maker=None, host="hooks.example.com", **fields):
        e = WebhookEndpoint(
            team=self.team,
            url=f"https://{host}/secret-path",
            events=list(events),
            created_by=maker or self.user2,
            **fields,
        )
        e.set_secret(generate_secret())
        e.save()
        return e

    def send(self, event, **scope):
        """How many webhooks one event of this scope is queued for."""
        before = WebhookDelivery.objects.count()
        with self.captureOnCommitCallbacks(execute=True):
            enqueue_event(self.team.team_id, event, {"x": 1}, scope)
        return WebhookDelivery.objects.count() - before


class WhatIsSentTests(ReachBase):
    def test_every_project_means_those_the_maker_is_in(self):
        self.endpoint(EVENT_TASK_CREATED, EVENT_TASK_COMMENT_CREATED)
        for event in (EVENT_TASK_CREATED, EVENT_TASK_COMMENT_CREATED):
            with self.subTest(event=event):
                self.assertEqual(self.send(event, project_id=self.open.project_id), 1)
                self.assertEqual(self.send(event, project_id=self.closed.project_id), 0)
                self.assertEqual(self.send(event, project_id=None), 0)

    def test_an_account_that_is_cut_off_sends_nothing(self):
        for maker in (self.user2, self.user):  # an editor, and the owner of the team
            with self.subTest(maker=maker.username):
                hook = self.endpoint(EVENT_TASK_CREATED, maker=maker)
                ProjectMembers.objects.get_or_create(
                    team=self.team, project=self.open, attendee=maker
                )
                self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 1)
                CustomUser.objects.filter(pk=maker.pk).update(is_active=False)
                self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 0)
                hook.refresh_from_db()
                self.assertFalse(hook.is_active)

    def test_a_named_project_ends_when_the_maker_leaves_it(self):
        self.endpoint(EVENT_TASK_CREATED, project_ids=[self.open.project_id])
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 1)
        ProjectMembers.objects.filter(project=self.open, attendee=self.user2).delete()
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 0)
        self.assertTrue(WebhookEndpoint.objects.get().is_active)

    def test_a_named_chat_ends_when_the_maker_leaves_it(self):
        chat = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="Plans")
        seat = ChannelMember.objects.create(channel=chat, user=self.user2, role="member")
        self.endpoint(EVENT_MESSAGE_CREATED, channel_ids=[str(chat.id)])
        self.assertEqual(self.send(EVENT_MESSAGE_CREATED, channel_id=str(chat.id)), 1)
        seat.is_deleted = True
        seat.save()
        self.assertEqual(self.send(EVENT_MESSAGE_CREATED, channel_id=str(chat.id)), 0)

    def test_each_maker_is_asked_alone(self):
        self.endpoint(EVENT_TASK_CREATED)
        self.endpoint(EVENT_TASK_CREATED, maker=self.user)
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.closed.project_id), 1)
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 2)

    def test_only_a_project_the_person_is_in_can_be_named(self):
        self.authenticate(self.user2)
        for project, status in ((self.open, 201), (self.closed, 400)):
            res = self.client.post(
                "/api/v2/webhooks/",
                {
                    "team_id": str(self.team.team_id),
                    "url": "https://example.com/hook",
                    "events": [EVENT_TASK_CREATED],
                    "project_ids": [project.project_id],
                },
                format="json",
            )
            self.assertEqual(res.status_code, status, res.data)


class PauseTests(ReachBase):
    def setUp(self):
        super().setUp()
        self.hook = self.endpoint(EVENT_TASK_CREATED)
        self.other = self.endpoint(EVENT_TASK_CREATED, maker=self.user, host="mine.example.com")

    def assert_paused_and_told(self):
        self.hook.refresh_from_db()
        self.other.refresh_from_db()
        self.assertFalse(self.hook.is_active)
        self.assertIsNotNone(self.hook.disabled_at)
        self.assertTrue(self.other.is_active, "another person's webhook goes on")
        event = SecurityEvent.objects.get(action=SecurityAction.WEBHOOK_PAUSED)
        self.assertEqual((event.team_id, event.target_label), (self.team.pk, "hooks.example.com"))
        (sent,) = mail.outbox
        self.assertEqual(sent.to, [self.user.email])
        self.assertIn("hooks.example.com", sent.body)
        self.assertNotIn("secret-path", sent.body)
        self.assertNotIn("mine.example.com", sent.body)
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 1)
        self.assertEqual(len(mail.outbox), 1, "told once")

    def test_when_the_maker_is_removed(self):
        with self.captureOnCommitCallbacks(execute=True):
            remove_team_member(self.team.team_id, self.user2.pk)
        self.assert_paused_and_told()

    def test_when_the_maker_becomes_a_viewer(self):
        self.authenticate(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.put(
                "/api/v2/team/member-role/",
                {
                    "team_id": str(self.team.team_id),
                    "user_id": str(self.user2.pk),
                    "member_role": VIEWER,
                },
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        self.assert_paused_and_told()

    def test_at_the_next_event_when_it_was_missed(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        ProjectMembers.objects.filter(attendee=self.user2).delete()
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 1)
        self.assert_paused_and_told()

    def test_one_that_nobody_made_does_not_send(self):
        WebhookEndpoint.objects.filter(pk=self.hook.pk).update(created_by=None)
        self.assertEqual(self.send(EVENT_TASK_CREATED, project_id=self.open.project_id), 1)
        self.hook.refresh_from_db()
        self.assertFalse(self.hook.is_active)

    def test_a_failure_does_not_keep_anybody_on_the_team(self):
        with (
            mock.patch("origin.services.webhook_reach.running", side_effect=RuntimeError),
            self.assertLogs("origin.services.webhook_reach", "ERROR"),
        ):
            remove_team_member(self.team.team_id, self.user2.pk)
        self.assertTrue(TeamMembers.objects.get(team=self.team, attendee=self.user2).is_deleted)


class MailTests(SimpleTestCase):
    def test_every_language_renders(self):
        for lang in webhook_pause_alert.LOCALES:
            with self.subTest(lang=lang):
                message = webhook_pause_alert.build_message(
                    CustomUser(username="Jo", language=lang),
                    team_name="Ops\r\nBcc: x",
                    maker_name="Sam",
                    hosts=[f"h{n}.example.com" for n in range(7)] + ["h0.example.com"],
                )
                text = message["subject"] + "".join(message["context"].values())
                self.assertNotIn("{", text)
                self.assertNotIn("\n", text)
                self.assertIn("h4.example.com ...", text)
                self.assertNotIn("h5.example.com", text)
