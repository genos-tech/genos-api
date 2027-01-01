from django.urls import path

from origin.views.note.chat_note_views import *
from origin.views.note.collab_access_views import (
    CollabAccessCheckBatchView,
    CollabAccessCheckView,
)
from origin.views.note.favorite_note_views import *
from origin.views.note.html_note_views import (
    HtmlNoteFrameView,
    HtmlNoteImportView,
    HtmlNotePageView,
    HtmlNoteView,
)
from origin.views.note.note_decision_views import NoteDecisionListView
from origin.views.note.note_folder_tag_views import (
    NoteFolderTagLinkView,
    NoteFolderTagView,
)
from origin.views.note.note_markdown_views import NoteMarkdownView
from origin.views.note.note_role_views import (
    NoteRoleCheckView,
    NoteRoleListView,
    NoteRoleView,
    SharedPersonalNoteMetaView,
)
from origin.views.note.note_tag_views import NoteTagLinksView, NoteTagLinkView, NoteTagView
from origin.views.note.note_template_views import NoteTemplateView
from origin.views.note.note_version_views import (
    NoteVersionDetailView,
    NoteVersionListView,
    NoteVersionRestoreView,
)
from origin.views.note.personal_note_folder_views import (
    PersonalNoteFolderView,
    PersonalNoteMoveView,
)
from origin.views.note.personal_note_views import *
from origin.views.note.recent_note_views import *
from origin.views.note.task_note_views import *
from origin.views.note.team_note_folder_views import (
    TeamNoteFolderMemberView,
    TeamNoteFolderView,
    TeamNoteMetaView,
)

urlpatterns = [
    path("api/v2/note/template/", NoteTemplateView.as_view(), name="note_template"),
    path("api/v2/note/personal/", PersonalNoteMasterView.as_view(), name="personal_note"),
    path(
        "api/v2/note/personal/single/",
        SinglePersonalNoteView.as_view(),
        name="personal_single_note",
    ),
    path("api/v2/note/personal/all/", AllPersonalNotesView.as_view(), name="all_personal_notes"),
    path(
        "api/v2/note/personal/meta/", AllPersonalNoteMetaView.as_view(), name="personal_note_meta"
    ),
    path(
        "api/v2/note/personal/attachment/",
        PersonalNoteAttachmentView.as_view(),
        name="personal_attachment",
    ),
    path(
        "api/v2/note/personal/shared/meta/",
        SharedPersonalNoteMetaView.as_view(),
        name="shared_personal_note_meta",
    ),
    # Sidebar folders (personal-only organization layer)
    path(
        "api/v2/note/personal/folder/",
        PersonalNoteFolderView.as_view(),
        name="personal_note_folder",
    ),
    path(
        "api/v2/note/personal/move/",
        PersonalNoteMoveView.as_view(),
        name="personal_note_move",
    ),
    # Team Notes — the shared "general" space. Notes here are personal
    # notes (note_type=1); the FOLDER carries the ACL.
    path(
        "api/v2/note/team/folder/",
        TeamNoteFolderView.as_view(),
        name="team_note_folder",
    ),
    path(
        "api/v2/note/team/folder/member/",
        TeamNoteFolderMemberView.as_view(),
        name="team_note_folder_member",
    ),
    path(
        "api/v2/note/team/meta/",
        TeamNoteMetaView.as_view(),
        name="team_note_meta",
    ),
    # Team-scoped folder tag vocabulary + per-folder links.
    path(
        "api/v2/note/team/tag/",
        NoteFolderTagView.as_view(),
        name="note_folder_tag",
    ),
    path(
        "api/v2/note/team/folder/tag/",
        NoteFolderTagLinkView.as_view(),
        name="note_folder_tag_link",
    ),
    # Tags on notes of every family (MIP-3276): the team's vocabulary, which tags the notes carry,
    # and setting the tags of one note.
    path("api/v2/note/tag/", NoteTagView.as_view(), name="note_tag"),
    path("api/v2/note/tag/links/", NoteTagLinksView.as_view(), name="note_tag_links"),
    path("api/v2/note/tag/link/", NoteTagLinkView.as_view(), name="note_tag_link"),
    # The Decisions list (MIP-4234).
    path("api/v2/note/decisions/", NoteDecisionListView.as_view(), name="note_decisions"),
    path("api/v2/note/task/", TaskNoteMasterView.as_view(), name="task_note"),
    path(
        "api/v2/note/task/single/",
        SingleTaskNoteView.as_view(),
        name="task_single_note",
    ),
    path("api/v2/note/task/all/", AllTaskNotesView.as_view(), name="all_task_notes"),
    path("api/v2/note/task/meta/", AllTaskNoteMetaView.as_view(), name="task_note_meta"),
    path(
        "api/v2/note/task/attachment/",
        TaskNoteAttachmentView.as_view(),
        name="task_attachment",
    ),
    path("api/v2/note/task/move/", TaskNoteMoveView.as_view(), name="task_note_move"),
    path("api/v2/note/chat/", ChatNoteMasterView.as_view(), name="chat_note"),
    path(
        "api/v2/note/chat/single/",
        SingleChatNoteView.as_view(),
        name="chat_single_note",
    ),
    path("api/v2/note/chat/all/", AllChatNotesView.as_view(), name="all_chat_notes"),
    path("api/v2/note/chat/meta/", AllChatNoteMetaView.as_view(), name="task_note_meta"),
    path(
        "api/v2/note/chat/attachment/",
        ChatNoteAttachmentView.as_view(),
        name="chat_attachment",
    ),
    path(
        "api/v2/note/chat/subs/",
        ChatSubNotesView.as_view(),
        name="chat_sub_notes",
    ),
    path("api/v2/note/chat/move/", ChatNoteMoveView.as_view(), name="chat_note_move"),
    # Favorite note endpoints
    path(
        "api/v2/note/favorite/",
        NoteFavoriteView.as_view(),
        name="note_favorite",
    ),
    path(
        "api/v2/note/favorite/folder/",
        NoteFolderFavoriteView.as_view(),
        name="note_folder_favorite",
    ),
    path(
        "api/v2/note/favorite/meta/",
        AllFavoriteNotesMetaView.as_view(),
        name="all_favorite_notes_meta",
    ),
    path(
        "api/v2/note/favorite/check/",
        CheckNoteFavoriteView.as_view(),
        name="check_note_favorite",
    ),
    # Recent note endpoints
    path(
        "api/v2/note/recent/",
        RecordNoteOpenView.as_view(),
        name="record_note_open",
    ),
    path(
        "api/v2/note/recent/meta/",
        AllRecentNotesMetaView.as_view(),
        name="all_recent_notes_meta",
    ),
    # Role / sharing endpoints
    path(
        "api/v2/note/role/",
        NoteRoleView.as_view(),
        name="note_role",
    ),
    path(
        "api/v2/note/role/all/",
        NoteRoleListView.as_view(),
        name="note_role_all",
    ),
    path(
        "api/v2/note/role/check/",
        NoteRoleCheckView.as_view(),
        name="note_role_check",
    ),
    # Collab (Hocuspocus) document-open gate. Supersedes the note-only
    # probe above for genos-collab: it covers every document prefix,
    # including `task-body:`, and denies the ones it doesn't know.
    path(
        "api/v2/collab/access/check/",
        CollabAccessCheckView.as_view(),
        name="collab_access_check",
    ),
    path(
        "api/v2/collab/access/check/batch/",
        CollabAccessCheckBatchView.as_view(),
        name="collab_access_check_batch",
    ),
    # Version / history endpoints
    path(
        "api/v2/note/version/all/",
        NoteVersionListView.as_view(),
        name="note_version_all",
    ),
    path(
        "api/v2/note/version/",
        NoteVersionDetailView.as_view(),
        name="note_version_detail",
    ),
    path(
        "api/v2/note/version/restore/",
        NoteVersionRestoreView.as_view(),
        name="note_version_restore",
    ),
    # Markdown to note blocks and back, for a client without an editor (MIP-4188). Stores nothing.
    path("api/v3/notes/markdown/", NoteMarkdownView.as_view(), name="note_markdown"),
    # HTML notes (MIP-2214): the saved page, under the note's own ACL. 404 while HTML_NOTES is off.
    # Import a `.html` file as a new HTML note (MIP-2215): the web twin of the MCP `save_html_note`.
    path(
        "api/v3/notes/html/import/",
        HtmlNoteImportView.as_view(),
        name="note_html_import",
    ),
    path(
        "api/v3/notes/<str:note_type>/<int:note_id>/html",
        HtmlNoteView.as_view(),
        name="note_html",
    ),
    # (MIP-2228) the viewer's short-lived frame URL, under the same read ACL ...
    path(
        "api/v3/notes/<str:note_type>/<int:note_id>/html/frame",
        HtmlNoteFrameView.as_view(),
        name="note_html_frame",
    ),
    # ... and the page it points at: public, the signed token is the capability, own header policy.
    path("h/<str:token>", HtmlNotePageView.as_view(), name="note_html_page"),
]
