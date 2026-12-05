"""MIP-2810: a guest sees no mention groups, so the task comment mention list, `get_timeline` and
`get_item_line` must not name the people a body mentions only through a group."""

from origin.models.chat.unified_models import MessageMention
from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser as User
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskCommentMentionFact
from origin.services import item_lines, timeline
from origin.tests.test_item_lines import LineBase, chip


class GuestGroupMentionReadTests(LineBase):
    def setUp(self):
        super().setUp()
        self.guest = User.objects.create_user(
            username="guest2810", email="g@2810.test", password="x"
        )
        self.grouped = User.objects.create_user(
            username="grouped2810", email="gr@2810.test", password="x"
        )
        self.named = User.objects.create_user(
            username="named2810", email="n@2810.test", password="x"
        )
        for member in (self.grouped, self.named):
            TeamMembers.objects.create(team=self.team, attendee=member)
        for member in (self.guest, self.grouped, self.named):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=member)
        self.task = self.make_task()
        self.content = [
            {"type": "mentionGroup", "props": {"groupId": "1"}},
            {"type": "mention", "props": {"userId": str(self.named.id)}},
        ]
        comment = self.comment(
            self.task, self.user, 5, body=[{"type": "paragraph", "content": self.content}]
        )
        self.comment_id = comment.comment_id
        for who in (self.grouped, self.named):
            TaskCommentMentionFact.objects.create(
                team=self.team,
                task=self.task,
                comment_id=comment.comment_id,
                mentioned_user=who,
            )
        self.gm = self.channel([self.user, self.guest, self.grouped, self.named])
        message = self.message(
            self.gm,
            self.user,
            10,
            body=[{"type": "paragraph", "content": [*self.content, chip(self.task.task_id)]}],
        )
        for who in (self.grouped, self.named):
            MessageMention.objects.create(message=message, mentioned_user=who)

    def ctx_of(self, user):
        from origin.search_engine.agent.tools.base import ToolContext

        return ToolContext(team_id=str(self.team.team_id), user_id=str(user.id))

    def mention_list(self, user):
        self.client.credentials()
        self.client.force_authenticate(user)
        res = self.client.get(
            "/api/v2/task/comment/mention/",
            {
                "team_id": str(self.team.team_id),
                "task_id": self.task.task_id,
                "comment_id": self.comment_id,
            },
        )
        self.assertEqual(res.status_code, 200, res.data)
        return {str(u) for u in res.data}

    def results(self, user):
        ctx = self.ctx_of(user)
        return {
            "timeline task": timeline.timeline(ctx, "task", self.task.task_id),
            "timeline chat": timeline.timeline(ctx, "chat", str(self.gm.id)),
            "item line": item_lines.line_for_item(ctx, self.task.task_id, self.since, self.until),
        }

    def test_guest_reads_only_direct_mentions(self):
        self.assertEqual(self.mention_list(self.guest), {str(self.named.id)})
        for name, result in self.results(self.guest).items():
            blob = str(result)
            self.assertIn("named2810", blob, name)
            self.assertNotIn("grouped2810", blob, name)
            self.assertNotIn(str(self.grouped.id), blob, name)

    def test_member_reads_are_unchanged(self):
        self.assertEqual(self.mention_list(self.user), {str(self.named.id), str(self.grouped.id)})
        for name, result in self.results(self.user).items():
            self.assertIn("grouped2810", str(result), name)

    def test_author_outside_the_team_reads_their_own_rows(self):
        # genos-sockets diffs an edit against this list with the author's token, after the body
        # has changed: narrowing it would keep a removed mention for ever.
        from origin.models.task.task_models import TaskComments

        TaskComments.objects.filter(task=self.task).update(
            sender=self.guest,
            comment_body=[{"type": "paragraph", "content": [self.content[0]]}],
        )
        self.assertEqual(self.mention_list(self.guest), {str(self.named.id), str(self.grouped.id)})
