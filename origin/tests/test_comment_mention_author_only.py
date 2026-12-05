"""MIP-2823: only a comment's author may add or remove its mention rows. Anyone else is answered
like a missing comment, so the answer says nothing about who is mentioned."""

from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskCommentMentionFact
from origin.tests.test_task_endpoint_access import MENTION, TaskEndpointAccessBase


class CommentMentionAuthorOnlyTests(TaskEndpointAccessBase):
    def setUp(self):
        super().setUp()
        self._comment(self.user, mentions=[self.user, self.user2])
        TaskCommentMentionFact.objects.create(
            team=self.team, task=self.task, comment_id=1, mentioned_user=self.user2
        )

    def _delete(self, mentioned, comment_id=1):
        return self.client.delete(
            f"{MENTION}?team_id={self.team.team_id}&task_id={self.task.task_id}"
            f"&comment_id={comment_id}&mentioned_user_ids={mentioned.id}"
        )

    def _post(self, mentioned, comment_id=1):
        return self.client.post(
            MENTION,
            {
                "team_id": str(self.team.team_id),
                "task_id": self.task.task_id,
                "comment_id": comment_id,
                "mentioned_user_ids": [str(mentioned.id)],
            },
            format="json",
        )

    def _mentioned(self):
        return set(TaskCommentMentionFact.objects.values_list("mentioned_user_id", flat=True))

    def _guest(self):
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.outsider)
        return self.outsider

    def test_a_non_author_cannot_delete_and_cannot_tell_who_is_mentioned(self):
        for caller in (self.user2, self._guest()):
            self.client.credentials()
            self.authenticate(caller)
            hit, miss = self._delete(self.user2), self._delete(self.user)
            self.assertEqual(hit.status_code, 404)
            self.assertEqual((hit.status_code, hit.data), (miss.status_code, miss.data))
            self.assertEqual(self._mentioned(), {self.user2.id})

    def test_a_non_author_cannot_add_a_mention(self):
        for caller in (self.user2, self._guest()):
            self.client.credentials()
            self.authenticate(caller)
            theirs, missing = self._post(self.user), self._post(self.user, comment_id=99)
            self.assertEqual(theirs.status_code, 404)
            self.assertEqual((theirs.status_code, theirs.data), (missing.status_code, missing.data))
            self.assertEqual(self._mentioned(), {self.user2.id})

    def test_the_author_still_adds_and_removes(self):
        self.authenticate(self.user)
        self.assertEqual(self._post(self.user).status_code, 201)
        self.assertEqual(self._mentioned(), {self.user.id, self.user2.id})
        self.assertEqual(self._delete(self.user2).status_code, 204)
        self.assertEqual(self._mentioned(), {self.user.id})
