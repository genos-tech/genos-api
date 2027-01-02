"""Who reads one milestone (MIP-3621).

`GET /api/v2/milestone/<id>/` answers the project's members, a person who may open the
milestone's own task (`can_access_task`: its assignee and its reporter while on the team), and
every other assignee of the milestone while on the team.
For a person off the project it is a read only: every milestone write, the project's
milestone list and its folders are for the project's members.
"""

from django.contrib.auth import get_user_model
from django.urls import reverse

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.services.milestone_service import create_milestone
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.scope_guards import can_access_task

User = get_user_model()

MISSING = 987_654_321


def _user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw12345!")


class Base(BaseAPITestCase):
    """self.user owns the team and the project; self.user2 is a project member; `holder` is on the
    team and not on the project, and is the milestone's assignee."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Holders",
            code="HOL",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self.holder = _user("holder")
        TeamMembers.objects.create(team=self.team, attendee=self.holder)
        self.milestone = create_milestone(
            self.project,
            reporter_id=self.user.id,
            title="Launch",
            assignee_ids=[self.holder.id],
        )
        self.url = reverse("milestone_detail", args=[self.milestone.milestone_id])

    def read_as(self, person, url=None):
        self.authenticate(person)
        return self.client.get(url or self.url)

    def assertRefused(self, response):
        """The answer for a milestone that is not there, word for word."""
        self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(response.data, {"error": "Milestone not found."})

    def fresh(self):
        return MilestoneMaster.objects.get(milestone_id=self.milestone.milestone_id)


class ReadTests(Base):
    def test_a_project_member_reads_it(self):
        res = self.read_as(self.user2)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["milestone"]["title"], "Launch")

    def test_the_assignee_off_the_project_reads_the_same_answer_as_a_member(self):
        as_member = self.read_as(self.user2)
        as_holder = self.read_as(self.holder)
        self.assertEqual(as_holder.status_code, 200, as_holder.data)
        self.assertEqual(as_holder.data, as_member.data)

    def test_the_reporter_off_the_project_reads_it(self):
        reporter = _user("reporter")
        TeamMembers.objects.create(team=self.team, attendee=reporter)
        other = create_milestone(self.project, reporter_id=reporter.id, title="Theirs")
        res = self.read_as(reporter, reverse("milestone_detail", args=[other.milestone_id]))
        self.assertEqual(res.status_code, 200, res.data)

    def test_it_is_for_the_milestone_the_person_holds_only(self):
        other = create_milestone(self.project, reporter_id=self.user.id, title="Another")
        self.assertRefused(
            self.read_as(self.holder, reverse("milestone_detail", args=[other.milestone_id]))
        )

    def test_an_assignee_who_left_the_team_is_refused(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.holder).update(is_deleted=True)
        self.assertRefused(self.read_as(self.holder))

    def test_a_stranger_is_refused_like_for_a_missing_milestone(self):
        stranger = _user("stranger")
        self.assertRefused(self.read_as(stranger))
        self.assertRefused(self.read_as(stranger, reverse("milestone_detail", args=[MISSING])))

    def test_a_team_member_who_holds_nothing_there_is_refused(self):
        bystander = _user("bystander")
        TeamMembers.objects.create(team=self.team, attendee=bystander)
        self.assertRefused(self.read_as(bystander))

    def test_the_assignee_of_a_deleted_milestone_is_refused(self):
        MilestoneMaster.objects.filter(pk=self.milestone.pk).update(is_deleted=True)
        self.assertRefused(self.read_as(self.holder))

    def test_the_assignee_is_refused_once_the_project_is_deleted(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assertRefused(self.read_as(self.holder))

    def test_a_refused_read_of_a_milestone_without_a_backing_task_writes_none(self):
        bare = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Old", reporter=self.user
        )
        MilestoneAssignees.objects.create(team=self.team, milestone=bare, user=self.holder)
        TeamMembers.objects.filter(team=self.team, attendee=self.holder).update(is_deleted=True)
        before = TaskMaster.objects.count()
        self.assertRefused(
            self.read_as(self.holder, reverse("milestone_detail", args=[bare.milestone_id]))
        )
        self.assertEqual(TaskMaster.objects.count(), before)


class LaterAssigneeTests(Base):
    """An assignee who is not written on the milestone's own task."""

    def setUp(self):
        super().setUp()
        self.second = _user("second")
        self.seat = TeamMembers.objects.create(team=self.team, attendee=self.second)
        # One assignee per milestone (MIP-4385): the task row still names the person before,
        # as a row written by an older release can.
        MilestoneAssignees.objects.filter(milestone=self.milestone).delete()
        MilestoneAssignees.objects.create(
            team=self.team, milestone=self.milestone, user=self.second
        )

    def test_they_read_the_same_answer_as_a_member(self):
        self.assertNotEqual(self.fresh().task.assignee_id, self.second.id)
        as_member = self.read_as(self.user2)
        as_second = self.read_as(self.second)
        self.assertEqual(as_second.status_code, 200, as_second.data)
        self.assertEqual(as_second.data, as_member.data)

    def test_they_are_refused_after_they_leave_the_team(self):
        TeamMembers.objects.filter(pk=self.seat.pk).update(is_deleted=True)
        self.assertRefused(self.read_as(self.second))

    def test_it_is_for_the_milestone_they_are_assigned_to_only(self):
        other = create_milestone(self.project, reporter_id=self.user.id, title="Another")
        self.assertRefused(
            self.read_as(self.second, reverse("milestone_detail", args=[other.milestone_id]))
        )

    def test_they_read_a_milestone_that_has_no_backing_task_yet(self):
        bare = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Old", reporter=self.user
        )
        MilestoneAssignees.objects.create(team=self.team, milestone=bare, user=self.second)
        res = self.read_as(self.second, reverse("milestone_detail", args=[bare.milestone_id]))
        self.assertEqual(res.status_code, 200, res.data)

    def test_they_may_not_open_the_milestones_task(self):
        self.assertFalse(can_access_task(self.fresh().task_id, self.second.id))

    def test_their_patch_and_delete_are_refused_and_change_nothing(self):
        self.authenticate(self.second)
        self.assertRefused(self.client.patch(self.url, {"title": "Mine"}, format="json"))
        self.assertRefused(self.client.delete(self.url))
        self.assertEqual(self.fresh().title, "Launch")
        self.assertFalse(self.fresh().is_deleted)


class ReadOnlyTests(Base):
    """The assignee off the project, on everything but the one read."""

    def setUp(self):
        super().setUp()
        self.authenticate(self.holder)

    def test_a_patch_is_refused_and_changes_nothing(self):
        self.assertRefused(self.client.patch(self.url, {"title": "Mine"}, format="json"))
        self.assertEqual(self.fresh().title, "Launch")

    def test_a_delete_is_refused_and_changes_nothing(self):
        self.assertRefused(self.client.delete(self.url))
        self.assertFalse(self.fresh().is_deleted)

    def test_adding_and_removing_an_assignee_are_refused(self):
        add = reverse("milestone_assignees_add", args=[self.milestone.milestone_id])
        self.assertRefused(self.client.post(add, {"user_id": self.user2.id}, format="json"))
        remove = reverse(
            "milestone_assignees_remove",
            args=[self.milestone.milestone_id, self.holder.id],
        )
        self.assertRefused(self.client.delete(remove))
        self.assertEqual(
            list(
                MilestoneAssignees.objects.filter(milestone=self.milestone).values_list(
                    "user_id", flat=True
                )
            ),
            [self.holder.id],
        )

    def test_a_create_in_the_project_is_refused(self):
        res = self.client.post(
            reverse("milestone_create"),
            {"project_id": self.project.project_id, "title": "New"},
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)

    def test_the_milestone_list_and_the_folders_are_refused(self):
        for name in ("project_milestones", "milestone_folder_list"):
            res = self.client.get(reverse(name), {"project_id": self.project.project_id})
            self.assertEqual(res.status_code, 404, f"{name}: {res.data}")
