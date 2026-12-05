"""MIP-2849: a comment's mention rows follow the stored comment and the task's team."""

from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskCommentMentionFact, TaskComments
from origin.tests.test_task_endpoint_access import MENTION, TaskEndpointAccessBase


def _mention(user):
    return {"type": "mention", "props": {"userId": str(user.id)}}


class CommentMentionRowsTests(TaskEndpointAccessBase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)

    def _stored(self, *chips):
        TaskComments.objects.create(
            task=self.task,
            sender=self.user,
            comment_id=1,
            comment_body=[{"type": "paragraph", "content": list(chips)}],
        )

    def _post(self, mentioned, team_id=None):
        return self.client.post(
            MENTION,
            {
                "team_id": str(team_id or self.team.team_id),
                "task_id": self.task.task_id,
                "comment_id": 1,
                "mentioned_user_ids": mentioned,
            },
            format="json",
        )

    def _delete(self, ids, team_id=None):
        return self.client.delete(
            f"{MENTION}?team_id={team_id or self.team.team_id}&task_id={self.task.task_id}"
            f"&comment_id=1&mentioned_user_ids={ids}"
        )

    def _rows(self):
        return set(TaskCommentMentionFact.objects.values_list("team_id", "mentioned_user_id"))

    def _group(self, member):
        group = MentionGroupMaster.objects.create(team=self.team, group_name="g")
        MentionGroupMembers.objects.create(group=group, user=member)
        return {"type": "mentionGroup", "props": {"groupId": str(group.group_id)}}

    def test_the_team_is_the_tasks_own(self):
        self._stored(_mention(self.user2))
        other = TeamMaster.objects.create(team_name="O", team_email="o@x.com", owner=self.user)
        res = self._post([str(self.user2.id)], team_id=other.team_id)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})
        listed = self.client.get(
            f"{MENTION}?team_id={other.team_id}&task_id={self.task.task_id}&comment_id=1"
        )
        self.assertEqual([str(u) for u in listed.data], [str(self.user2.id)])
        self.assertEqual(self._delete(self.user2.id, team_id=other.team_id).status_code, 204)
        self.assertEqual(self._rows(), set())

    def test_only_people_the_stored_comment_mentions_get_a_row(self):
        self._stored(_mention(self.user2))
        res = self._post([str(self.user2.id), str(self.user.id), "nobody", 5])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})

    def test_a_group_in_the_comment_covers_its_members(self):
        self._stored(self._group(self.user2))
        self.assertEqual(self._post([str(self.user2.id)]).status_code, 201)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})

    def test_anything_but_a_list_is_refused(self):
        self._stored(_mention(self.user2))
        for value in ({str(self.user2.id): 1}, str(self.user2.id), None, 3):
            with self.subTest(value=value):
                self.assertEqual(self._post(value).status_code, 400)
        self.assertEqual(self._rows(), set())

    def test_a_refused_batch_writes_nothing(self):
        self._stored(_mention(self.user2), _mention(self.user))
        self._post([str(self.user2.id)])
        res = self._post([str(self.user.id), str(self.user2.id)])
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})

    def test_delete_refuses_a_value_that_is_no_id(self):
        self._stored(_mention(self.user2))
        self._post([str(self.user2.id)])
        res = self._delete(f"{self.user2.id},nobody")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})

    def test_delete_is_all_or_nothing(self):
        self._stored(_mention(self.user2))
        self._post([str(self.user2.id)])
        self.assertEqual(self._delete(f"{self.user2.id},{self.user.id}").status_code, 404)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})

    def test_a_former_members_answers_do_not_depend_on_group_rows(self):
        self._stored(self._group(self.user2))
        self._post([str(self.user2.id)])
        # The author is now outside the team and reaches the task through the project only.
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=self.user2)
        ProjectMembers.objects.get_or_create(
            team=self.team, project=self.project, attendee=self.user
        )
        post = self._post([str(self.user2.id)])
        self.assertEqual((post.status_code, post.data), (201, []))
        self.assertEqual(self._delete(self.user2.id).status_code, 204)
        for no_row in (self.user.id, self.outsider.id):
            self.assertEqual(self._delete(no_row).status_code, 204)
        self.assertEqual(self._rows(), {(self.team.team_id, self.user2.id)})
