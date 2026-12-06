"""The compact form of a send's activity rows (MIP-2896): nothing lost, and only on request."""

import json

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Activity, Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import TeamMembers
from origin.serializers.chat.unified_serializers import ActivitySerializer
from origin.tests.test_base import BaseAPITestCase


class ActivityBatchTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.channel = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="g")
        ChannelMember.objects.create(channel=self.channel, user=self.user, role="owner")
        User = get_user_model()
        self.members = []
        for i in range(30):
            user = User.objects.create_user(
                username=f"b{i}", email=f"b{i}@example.com", password="pw123456"
            )
            TeamMembers.objects.create(team=self.team, attendee=user)
            ChannelMember.objects.create(channel=self.channel, user=user)
            self.members.append(user)

    def _post(self, content, **extra):
        res = self.client.post(
            f"/api/v3/channels/{self.channel.id}/messages/",
            {"body": [{"type": "paragraph", "content": content}], "body_text": "hi", **extra},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content[:300])
        return res.json()

    def _stored_rows(self, message_id):
        """What each row serialises to on its own, as the full form always has."""
        rows = Activity.objects.filter(message_id=message_id)
        data = [ActivitySerializer(row).data for row in rows]
        return {row["id"]: row for row in json.loads(json.dumps(data, default=str))}

    @staticmethod
    def _expand(batch):
        return [{**batch["shared"], **row} for row in batch["rows"]]

    def test_rebuilt_rows_are_the_rows_themselves(self):
        mention = [{"type": "mention", "props": {"userId": str(self.members[3].id), "user": "b3"}}]
        for content in ("hello", mention):
            with self.subTest(content=content):
                body = self._post(content, compact_activities=True)
                self.assertNotIn("_v3_activities", body)
                rows = self._expand(body["_v3_activity_batch"])
                self.assertEqual({r["id"]: r for r in rows}, self._stored_rows(body["id"]))
                self.assertEqual(len(rows), 30)

    def test_the_full_form_is_unchanged_without_the_flag(self):
        body = self._post("hello")
        self.assertNotIn("_v3_activity_batch", body)
        rows = {r["id"]: r for r in body["_v3_activities"]}
        self.assertEqual(rows, self._stored_rows(body["id"]))

    def test_the_compact_form_writes_the_message_once(self):
        full = len(json.dumps(self._post("hello")["_v3_activities"]))
        batch = self._post("hello", compact_activities=True)["_v3_activity_batch"]
        self.assertEqual(sum("message" in row for row in batch["rows"]), 0)
        self.assertLess(len(json.dumps(batch)), full / 4)

    def test_a_send_with_nobody_to_notify_has_an_empty_batch(self):
        ChannelMember.objects.exclude(user=self.user).filter(channel=self.channel).delete()
        body = self._post("hello", compact_activities=True)
        self.assertEqual(self._expand(body["_v3_activity_batch"]), [])
