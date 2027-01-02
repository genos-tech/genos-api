from django.urls import path

from origin.views.task.conversion_views import (
    ConvertMilestoneToTaskView,
    ConvertTaskToMilestoneView,
)
from origin.views.task.milestone_favorite_views import (
    MilestoneFavoriteListView,
    MilestoneFavoriteOpenedView,
    MilestoneFavoriteView,
)
from origin.views.task.milestone_views import (
    MilestoneAssigneesView,
    MilestoneFolderListView,
    MilestoneFolderView,
    MilestoneView,
    ProjectMilestonesView,
)
from origin.views.task.search_views import *
from origin.views.task.sprint_views import (
    ProjectSprintsView,
    SprintConfigView,
    SprintView,
)
from origin.views.task.task_activity_views import (
    MilestoneBurndownView,
    TaskActivityListView,
    TaskBodyRestoreView,
    TaskVelocityView,
)
from origin.views.task.task_ai_ask_views import (
    ChatAiAsksView,
    CommentAiAsksView,
    TaskAiAskActView,
    TaskAiAsksView,
)
from origin.views.task.task_change_reads_views import TaskChangeReadsView
from origin.views.task.task_delivery_views import TaskDeliveryListView
from origin.views.task.task_export_views import TaskExportView
from origin.views.task.task_import_views import (
    TaskImportPreviewView,
    TaskImportRunsView,
    TaskImportUndoView,
    TaskImportView,
)
from origin.views.task.task_presence_views import TaskAgentPresenceView
from origin.views.task.task_progress_views import TaskProgressListView
from origin.views.task.task_query_search_views import SearchTasksView
from origin.views.task.task_question_answer_views import AnswerTaskQuestionView
from origin.views.task.task_questions_views import (
    OpenTaskQuestionsView,
    TaskQuestionsOfTaskView,
)
from origin.views.task.task_recent_views import RecentTasksView, RecordTaskOpenView
from origin.views.task.task_reminder_views import TaskReminderListView, TaskReminderView
from origin.views.task.task_repeat_views import TaskRepeatView
from origin.views.task.task_title_hint_views import TaskTitleHintView
from origin.views.task.task_views import *
from origin.views.task.tidy_views import (
    TaskNotSameView,
    TaskSameAsView,
    TidyCardView,
    TidyDateView,
    TidyFixView,
    TidyPlacesView,
    TidyUndoView,
)

# A view class that serves two routes answers on both with every handler it
# has, so a handler written for `<id>/` was reachable on the bare route and
# the other way round, and the call crashed binding its arguments (a
# TypeError, so a 500). Where one class serves routes of different shapes,
# each route names the methods it is for and the rest answer 405.
# `test_route_methods` holds every route here to that.
urlpatterns = [
    path("api/v2/task/", TaskMasterView.as_view(), name="task_create"),
    path(
        "api/v2/task/export/",
        TaskExportView.as_view(http_method_names=["get", "options"]),
        name="task_export",
    ),
    path(
        "api/v2/task/import/preview/",
        TaskImportPreviewView.as_view(http_method_names=["post", "options"]),
        name="task_import_preview",
    ),
    path(
        "api/v2/task/import/",
        TaskImportView.as_view(http_method_names=["post", "options"]),
        name="task_import",
    ),
    path(
        "api/v2/task/import/runs/",
        TaskImportRunsView.as_view(http_method_names=["get", "options"]),
        name="task_import_runs",
    ),
    path(
        "api/v2/task/import/runs/<uuid:run_id>/undo/",
        TaskImportUndoView.as_view(http_method_names=["get", "post", "options"]),
        name="task_import_undo",
    ),
    path("api/v2/task/<int:task_id>/repeat/", TaskRepeatView.as_view(), name="task_repeat"),
    path("api/v2/task/titleHint/", TaskTitleHintView.as_view(), name="task_title_hint"),
    path(
        "api/v2/task/<int:task_id>/not-same/<int:other_id>/",
        TaskNotSameView.as_view(),
        name="task_not_same",
    ),
    path("api/v2/task/<int:task_id>/tidy-fix/", TidyFixView.as_view(), name="task_tidy_fix"),
    path("api/v2/task/<int:task_id>/tidy-date/", TidyDateView.as_view(), name="task_tidy_date"),
    path(
        "api/v2/task/<int:task_id>/tidy-places/",
        TidyPlacesView.as_view(),
        name="task_tidy_places",
    ),
    path(
        "api/v2/task/<int:task_id>/same-as/<int:other_id>/",
        TaskSameAsView.as_view(),
        name="task_same_as",
    ),
    path("api/v2/task/tidy-undo/", TidyUndoView.as_view(), name="task_tidy_undo"),
    path("api/v2/task/tidy-card/<int:project_id>/", TidyCardView.as_view(), name="task_tidy_card"),
    path("api/v2/task/meta/", TaskMetaView.as_view(), name="task_meta"),
    path("api/v2/task/getTeamTasks/", GetTeamTasksView.as_view(), name="get_team_tasks"),
    path(
        "api/v2/task/getTeamTasksPage/",
        GetTeamTasksPageView.as_view(),
        name="get_team_tasks_page",
    ),
    path("api/v2/task/getProjectTasks/", GetProjectTasksView.as_view(), name="get_project_tasks"),
    path(
        "api/v2/task/getMyAssignedTasks/",
        GetMyAssignedTasksView.as_view(),
        name="get_my_assigned_tasks",
    ),
    path("api/v2/task/attachment/", TaskAttachmentsView.as_view(), name="manage_task_attachment"),
    path(
        "api/v2/task/body/attachment/",
        TaskBodyAttachmentView.as_view(),
        name="manage_task_body_attachment",
    ),
    path("api/v2/task/getTask/", GetTaskView.as_view(), name="get_task"),
    path("api/v2/task/childTasks/", ChildTaskView.as_view(), name="child_tasks"),
    path(
        "api/v2/task/getTaskByThreadId/",
        GetTaskByThreadIdView.as_view(),
        name="get_task_by_thread_id",
    ),
    path(
        "api/v2/task/convert-to-milestone/",
        ConvertTaskToMilestoneView.as_view(http_method_names=["post", "options"]),
        name="task_convert_to_milestone",
    ),
    path("api/v2/task/comment/", TaskCommentsView.as_view(), name="add_task_comment"),
    path("api/v2/task/activity/", TaskActivityListView.as_view(), name="task_activity_list"),
    path("api/v2/task/progress/", TaskProgressListView.as_view(), name="task_progress_list"),
    path(
        "api/v2/task/questions/open/",
        OpenTaskQuestionsView.as_view(http_method_names=["get", "options"]),
        name="task_questions_open",
    ),
    path(
        "api/v2/task/questions/by-task/",
        TaskQuestionsOfTaskView.as_view(http_method_names=["get", "options"]),
        name="task_questions_by_task",
    ),
    path(
        "api/v2/task/questions/answer/",
        AnswerTaskQuestionView.as_view(http_method_names=["post", "options"]),
        name="task_questions_answer",
    ),
    path(
        "api/v2/task/asks/by-task/",
        TaskAiAsksView.as_view(http_method_names=["get", "options"]),
        name="task_ai_asks_by_task",
    ),
    path(
        "api/v2/task/asks/act/",
        TaskAiAskActView.as_view(http_method_names=["post", "options"]),
        name="task_ai_asks_act",
    ),
    path(
        "api/v2/task/asks/comment/",
        CommentAiAsksView.as_view(http_method_names=["get", "post", "options"]),
        name="comment_ai_asks",
    ),
    path(
        "api/v2/task/asks/chat/",
        ChatAiAsksView.as_view(http_method_names=["get", "post", "options"]),
        name="chat_ai_asks",
    ),
    path(
        "api/v2/task/agentPresence/",
        TaskAgentPresenceView.as_view(http_method_names=["get", "options"]),
        name="task_agent_presence",
    ),
    path(
        "api/v2/task/activity/reads/",
        TaskChangeReadsView.as_view(http_method_names=["get", "options"]),
        name="task_change_reads",
    ),
    path(
        "api/v2/task/activity/restore-body/",
        TaskBodyRestoreView.as_view(),
        name="task_body_restore",
    ),
    path(
        "api/v2/task/deliveries/",
        TaskDeliveryListView.as_view(),
        name="task_delivery_list",
    ),
    path(
        "api/v2/task/burndown/",
        MilestoneBurndownView.as_view(),
        name="milestone_burndown",
    ),
    path(
        "api/v2/task/velocity/",
        TaskVelocityView.as_view(),
        name="task_velocity",
    ),
    # Dependencies (blocking / blocked-by)
    path(
        "api/v2/task/dependency/",
        TaskDependencyView.as_view(),
        name="task_dependency_create",
    ),
    path(
        "api/v2/task/dependency/list/",
        TaskDependencyView.as_view(),
        name="task_dependency_list",
    ),
    # Batched variant: the diagram resolves edges for a whole node set
    # in one request (?task_ids=1,2,3) instead of one per node.
    path(
        "api/v2/task/dependency/list-for-tasks/",
        TaskDependencyBatchListView.as_view(),
        name="task_dependency_list_batch",
    ),
    path(
        "api/v2/task/dependency/<int:dependency_id>/",
        TaskDependencyView.as_view(http_method_names=["delete", "options"]),
        name="task_dependency_detail",
    ),
    # Recents: the tasks the caller opened (MIP-1063)
    path(
        "api/v2/task/recent/",
        RecentTasksView.as_view(http_method_names=["get", "head", "options"]),
        name="task_recent_list",
    ),
    path(
        "api/v2/task/recent/open/",
        RecordTaskOpenView.as_view(http_method_names=["post", "options"]),
        name="task_recent_open",
    ),
    # Reminders on a task or milestone, private to the caller (MIP-3058)
    path(
        "api/v2/task/reminders/",
        TaskReminderListView.as_view(http_method_names=["get", "head", "options"]),
        name="task_reminder_list",
    ),
    path(
        "api/v2/task/<int:task_id>/reminder/",
        TaskReminderView.as_view(http_method_names=["post", "delete", "options"]),
        name="task_reminder",
    ),
    # Search
    path(
        "api/v2/search/teamTasks/",
        GetSearchTeamTasksView.as_view(),
        name="search_team_tasks",
    ),
    path(
        "api/v2/search/tasks/",
        SearchTasksView.as_view(http_method_names=["get", "head", "options"]),
        name="search_tasks",
    ),
    path(
        "api/v2/search/taskByDisplayId/",
        GetTaskByDisplayIdView.as_view(),
        name="task_by_display_id",
    ),
    # Reaction
    path(
        "api/v2/task/comment/reaction/",
        TaskCommentReactionView.as_view(),
        name="task_comment_reaction",
    ),
    # Mention
    path("api/v2/task/comment/mention/", TaskCommentMentionView.as_view(), name="comment_mention"),
    # Sprint
    path("api/v2/sprint/config/", SprintConfigView.as_view(), name="sprint_config"),
    path(
        "api/v2/sprint/",
        SprintView.as_view(http_method_names=["post", "options"]),
        name="sprint_create",
    ),
    path("api/v2/sprint/list/", ProjectSprintsView.as_view(), name="project_sprints"),
    path(
        "api/v2/sprint/<int:sprint_id>/",
        SprintView.as_view(http_method_names=["patch", "delete", "options"]),
        name="sprint_detail",
    ),
    # Milestone
    path(
        "api/v2/milestone/",
        MilestoneView.as_view(http_method_names=["post", "options"]),
        name="milestone_create",
    ),
    path("api/v2/milestone/list/", ProjectMilestonesView.as_view(), name="project_milestones"),
    path(
        "api/v2/milestone/folder/list/",
        MilestoneFolderListView.as_view(),
        name="milestone_folder_list",
    ),
    path(
        "api/v2/milestone/folder/",
        MilestoneFolderListView.as_view(),
        name="milestone_folder_create",
    ),
    path(
        "api/v2/milestone/folder/<int:folder_id>/",
        MilestoneFolderView.as_view(),
        name="milestone_folder_detail",
    ),
    path(
        "api/v2/milestone/favorite/list/",
        MilestoneFavoriteListView.as_view(http_method_names=["get", "head", "options"]),
        name="milestone_favorite_list",
    ),
    path(
        "api/v2/milestone/favorite/",
        MilestoneFavoriteView.as_view(http_method_names=["post", "delete", "options"]),
        name="milestone_favorite",
    ),
    path(
        "api/v2/milestone/favorite/opened/",
        MilestoneFavoriteOpenedView.as_view(http_method_names=["post", "options"]),
        name="milestone_favorite_opened",
    ),
    path(
        "api/v2/milestone/convert-to-task/",
        ConvertMilestoneToTaskView.as_view(http_method_names=["post", "options"]),
        name="milestone_convert_to_task",
    ),
    path(
        "api/v2/milestone/<int:milestone_id>/",
        MilestoneView.as_view(http_method_names=["get", "head", "patch", "delete", "options"]),
        name="milestone_detail",
    ),
    path(
        "api/v2/milestone/<int:milestone_id>/assignees/",
        MilestoneAssigneesView.as_view(http_method_names=["post", "options"]),
        name="milestone_assignees_add",
    ),
    path(
        "api/v2/milestone/<int:milestone_id>/assignees/<uuid:user_id>/",
        MilestoneAssigneesView.as_view(http_method_names=["delete", "options"]),
        name="milestone_assignees_remove",
    ),
]
