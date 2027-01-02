from django.db import models

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, drop_stale_custom_status
from origin.models.task.sprint_models import Sprint


class MilestoneFolder(models.Model):
    """A named group of milestones within a project (MIP-847), like a Jira
    epic over milestones.

    Independent of sprints: a milestone has a folder AND a sprint, and the
    sprint stays a chip. Any project member manages folders, as they do
    milestones. Deleting a folder leaves its milestones unfiled
    (`MilestoneMaster.folder` is SET_NULL); it never deletes work.
    """

    folder_id = models.BigAutoField(primary_key=True)
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        related_name="team_milestone_folders",
        to_field="team_id",
    )
    project = models.ForeignKey(
        ProjectMaster,
        on_delete=models.CASCADE,
        related_name="project_milestone_folders",
        to_field="project_id",
    )
    name = models.CharField(max_length=100)
    sort_order = models.IntegerField(default=0)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "name"], name="uniq_milestone_folder_per_project"
            )
        ]


class MilestoneMaster(models.Model):
    """Goal that groups multiple tasks within a project.

    Tasks reference a milestone via a nullable FK on `TaskMaster`.
    `sprint` is also nullable so milestones can be planned without a
    sprint or moved between sprints freely. Status reuses the task
    convention: Open | WIP | Pending | Closed | Deleted.
    """

    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        related_name="team_milestones",
        to_field="team_id",
    )
    project = models.ForeignKey(
        ProjectMaster,
        on_delete=models.CASCADE,
        related_name="project_milestones",
        to_field="project_id",
    )
    sprint = models.ForeignKey(
        Sprint,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sprint_milestones",
        to_field="sprint_id",
    )
    # Optional grouping folder (MIP-847). SET_NULL: deleting a folder
    # unfiles its milestones. Always in the milestone's own project; the
    # views enforce that and clear it on a project move.
    folder = models.ForeignKey(
        MilestoneFolder,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="folder_milestones",
        to_field="folder_id",
    )
    reporter = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="reported_milestones",
        to_field="id",
    )
    milestone_id = models.BigAutoField(primary_key=True, unique=True)
    # Backing TaskMaster row that owns the milestone's body, comments,
    # attachments and notes. Conceptually a milestone is a task with
    # `is_milestone=True`; we keep MilestoneMaster as a side-table for
    # milestone-only metadata (sprint linkage, multi-assignees, status
    # rollups). Tasks that "live in this milestone" use
    # `parent_task_id == task.task_id` so they appear as sub-tasks in
    # the table.
    #
    # Nullable for legacy rows; the views auto-create the backing task
    # the first time a milestone without one is read or mutated.
    # String reference avoids the circular import with TaskMaster.
    task = models.ForeignKey(
        "origin.TaskMaster",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="backed_milestone",
        to_field="task_id",
    )
    # Set when the milestone was turned back into an ordinary task (MIP-1042):
    # the task row it was. The milestone is retired (`is_deleted`) and unlinked
    # from that row (`task` is None), but its old id still reaches people through
    # links and search results, so reading it answers with this task instead of
    # "not found". Null for a milestone that was never converted, and for one
    # that was simply deleted.
    converted_to_task = models.ForeignKey(
        "origin.TaskMaster",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="converted_from_milestones",
        to_field="task_id",
    )
    title = models.CharField(max_length=255)
    description = models.JSONField(blank=True, null=True)
    status = models.CharField(default="Open")
    # As `TaskMaster.custom_status`; mirrored onto the backing task by `sync_backing_task`.
    custom_status = models.ForeignKey(
        "origin.ProjectStatus",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="status_milestones",
        to_field="status_id",
    )
    status_code = models.BigIntegerField(blank=True, null=True)
    priority = models.CharField(blank=True, null=True)
    priority_code = models.BigIntegerField(blank=True, null=True)
    effort_level = models.CharField(blank=True, null=True)
    effort_level_code = models.BigIntegerField(blank=True, null=True)
    start_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)
    tags = models.JSONField(blank=True, null=True)
    # External links (e.g. design docs, GitHub PRs). Mirrors
    # `TaskMaster.links` shape: a list of `{ id, url, title, isGitHub }`.
    # The frontend's `DynamicURLManager` writes/reads this field via the
    # milestone PATCH endpoint, exactly like it does for tasks. The
    # backing TaskMaster row is kept in sync by `_sync_backing_task` so
    # the table view (which reads from the backing row) stays
    # consistent.
    links = models.JSONField(blank=True, null=True)
    is_deleted = models.BooleanField(default=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        drop_stale_custom_status(self, kwargs)
        super().save(*args, **kwargs)


class MilestoneAssignees(models.Model):
    """A milestone's assignee: at most one row per milestone (MIP-4385). More people are
    Collaborators, on the milestone's backing task. Written by
    `milestone_service.sync_milestone_assignees`."""

    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        related_name="team_milestone_assignees",
        to_field="team_id",
    )
    milestone = models.ForeignKey(
        MilestoneMaster,
        on_delete=models.CASCADE,
        related_name="milestone_assignees",
        to_field="milestone_id",
    )
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="user_milestone_assignments",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["milestone", "user"],
                name="unique_milestone_assignee",
            ),
            models.UniqueConstraint(fields=["milestone"], name="one_assignee_per_milestone"),
        ]


class MilestoneFavorite(models.Model):
    """A milestone a user starred (MIP-1053), for the task sidebar's Favorites.

    Private to the user: nobody else sees the row. `team` is the team the
    user starred it in (a milestone of a project shared from another team is
    starred from the guest's own workspace), so the sidebar lists a team's
    favorites without touching the others. `ts_last_opened_at` is bumped
    when the user opens the milestone, and orders the list.
    """

    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        related_name="team_milestone_favorites",
        to_field="team_id",
    )
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="favorite_milestones",
        to_field="id",
    )
    milestone = models.ForeignKey(
        MilestoneMaster,
        on_delete=models.CASCADE,
        related_name="favorited_by",
        to_field="milestone_id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_last_opened_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "milestone"], name="unique_user_milestone_favorite"
            )
        ]
