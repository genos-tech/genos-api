"""`list_project_tags` and `list_sprints` answer a project's members and its owner while on the
team, the people `list_tasks` lets filter by that project, its tags and its sprints (MIP-3649).
"""

from __future__ import annotations

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.sprint_models import Sprint
from origin.search_engine.agent.tools import ToolForbidden
from origin.search_engine.agent.tools.list_project_tags import LIST_PROJECT_TAGS
from origin.search_engine.agent.tools.list_sprints import LIST_SPRINTS
from origin.tests.test_list_tasks_filter_scope import FilterBase


class ProjectLookupBase(FilterBase):
    def setUp(self):
        super().setUp()
        self.tag(self.owned, "release", 1)
        self.sprint = self.make_sprint(self.owned)

    def make_sprint(self, project):
        return Sprint.objects.create(
            team=self.team,
            project=project,
            name=f"{project.project_name} sprint",
            sequence_number=1,
            start_date="2026-10-01",
            end_date="2026-10-14",
        )

    def tags_of(self, user, project):
        out = LIST_PROJECT_TAGS.run({"project_id": project.project_id}, self.ctx_of(user))
        return [tag["name"] for tag in out["tags"]]

    def sprints_of(self, user, **args):
        out = LIST_SPRINTS.run(args, self.ctx_of(user))
        return {row["sprint_id"] for row in out["sprints"]}

    def assertRefused(self, user):
        with self.assertRaises(ToolForbidden):
            self.tags_of(user, self.owned)
        with self.assertRaises(ToolForbidden):
            self.sprints_of(user, project_id=self.owned.project_id)
        self.assertEqual(self.sprints_of(user), set())


class OwnerWithNoMemberRow(ProjectLookupBase):
    def test_the_owner_reads_the_tags(self):
        self.assertEqual(self.tags_of(self.owner, self.owned), ["release"])

    def test_the_owner_reads_the_sprints_by_project_and_across_projects(self):
        by_project = self.sprints_of(self.owner, project_id=self.owned.project_id)
        self.assertEqual(by_project, {self.sprint.sprint_id})
        self.assertEqual(self.sprints_of(self.owner), {self.sprint.sprint_id})

    def test_the_owner_of_a_hidden_project_reads_both(self):
        ProjectMaster.objects.filter(pk=self.owned.pk).update(is_hidden=True, is_private=True)
        self.assertEqual(self.tags_of(self.owner, self.owned), ["release"])
        self.assertEqual(
            self.sprints_of(self.owner, project_id=self.owned.project_id), {self.sprint.sprint_id}
        )

    def test_an_owner_who_left_the_team_is_refused(self):
        self.remove(self.owner)
        ProjectMaster.objects.filter(pk=self.owned.pk).update(owner=self.owner)
        ProjectMembers.objects.filter(project=self.owned).delete()
        self.assertRefused(self.owner)

    def test_someone_who_only_holds_a_task_there_is_refused(self):
        self.held("theirs", project=self.owned, assignee=self.holder)
        self.assertRefused(self.holder)

    def test_a_deleted_project_is_not_listed_for_its_owner(self):
        ProjectMaster.objects.filter(pk=self.owned.pk).update(is_deleted=True)
        self.assertEqual(self.sprints_of(self.owner), set())
