"""
URL routing for the unified `/api/v3/` chat surface.

Replaces the per-chat-type `/api/v2/{dm,gm,pm,mdm}/...` routes (in
sibling file `urls.py`). The legacy routes stay live during the rewrite
so the existing frontend keeps working; once the new FE ships, the
legacy `urls.py` block will be deleted.

URL shape (see plan §2):

  Channels
    GET    /api/v3/channels/                              list user's channels
    POST   /api/v3/channels/                              create DM/GM/MDM
    GET    /api/v3/channels/ids/                          id + kind only (socket room joins)
    GET    /api/v3/channels/{id}/                         single channel detail + members
    GET    /api/v3/channels/{id}/members/                 member roster
    POST   /api/v3/channels/{id}/members/                 add member(s) (GM/MDM only)
    DELETE /api/v3/channels/{id}/members/{user_id}/       remove a member
    GET    /api/v3/channels/{id}/shares/                  guest teams in an external chat
    POST   /api/v3/channels/{id}/join/                    self-join a public GM
    GET    /api/v3/channels/deleted/?team_id=             my soft-deleted groups (MIP-1715)
    POST   /api/v3/channels/{id}/restore/                 restore one (owner only)

  Huddles (calls in a chat; 404 while HUDDLES_ENABLED is off)
    POST   /api/v3/channels/{id}/huddle/join/             start or join: a LiveKit token
    GET    /api/v3/huddles/live/                          the huddles running in my chats
    POST   /api/v3/huddles/{id}/stay/                     alone in a call: keep it open
    POST   /api/v3/huddles/{id}/dismiss/                  "Not now" to a ringing huddle
    GET    /api/v3/huddles/{id}/together/                 tasks and notes on the call (ids only)
    POST   /api/v3/huddles/{id}/together/                 put one on (DELETE takes it off)
    GET    /api/v3/huddles/{id}/ring/                     whom somebody in the call can ring
    POST   /api/v3/huddles/{id}/ring/                     ring a chat member into the call
    POST   /api/v3/huddles/webhook/                       LiveKit's events (signed, not a person)

  Messages
    GET    /api/v3/channels/{id}/messages/?since=ISO      delta sync
    POST   /api/v3/channels/{id}/messages/                send a message
    GET    /api/v3/channels/{id}/messages/older/?before=  the page before a message
    GET    /api/v3/channels/{id}/messages/older/?thread_root_id=&before=
                                                          one thread's replies, newest page first
    GET    /api/v3/channels/{id}/messages/around/?message_id=|seq=|task_id=
                                                          one message with those around it
    GET    /api/v3/channels/{id}/threads/?since=ISO       thread-reply delta
    GET    /api/v3/messages/{id}/                         single message detail
    PATCH  /api/v3/messages/{id}/                         edit
    DELETE /api/v3/messages/{id}/                         soft-delete

  Attachments
    POST   /api/v3/messages/{id}/attachments/             upload a file (multipart)

  Reactions
    POST   /api/v3/messages/{id}/reactions/               add reaction (body: {emoji})
    DELETE /api/v3/messages/{id}/reactions/               remove reaction

  Read cursor
    PUT    /api/v3/channels/{id}/read_cursor/             advance cursor
    POST   /api/v3/channels/{id}/unread/                  mark unread (mine only)
    DELETE /api/v3/channels/{id}/unread/                  take the mark off

  Pin / Flag
    POST   /api/v3/channels/{id}/pin/                     pin channel
    DELETE /api/v3/channels/{id}/pin/                     unpin
    GET    /api/v3/pins/                                  list pinned channels
    POST   /api/v3/messages/{id}/flag/                    flag message
    DELETE /api/v3/messages/{id}/flag/                    unflag

  Personal tags (per-user PRIVATE labels on GM channels)
    GET    /api/v3/personal-tags/                         tags + assignments + default chips
    POST   /api/v3/personal-tags/                         create a tag
    PATCH  /api/v3/personal-tags/{tag_id}/                rename / recolor / pin
    DELETE /api/v3/personal-tags/{tag_id}/                delete (assignments cascade)
    PUT    /api/v3/channels/{id}/personal-tags/           replace the channel's tag set

  Drafts (yours only; 404 while CHAT_DRAFTS_ENABLED is off)
    GET    /api/v3/chat/drafts/                           the drafts waiting for you
    DELETE /api/v3/chat/drafts/{id}/                      discard one
"""

from django.urls import path

from origin.views.chat.activity_views_v3 import (
    ActivityCommentSurfaceView,
    ActivityListView,
    ActivityReadAllView,
    ActivityReadBatchView,
    ActivityReadView,
    ActivitySurfaceView,
    ActivityUnreadView,
)
from origin.views.chat.channel_restore_views import ChannelRestoreView, DeletedChannelListView
from origin.views.chat.channel_views import (
    ChannelDetailView,
    ChannelDirectoryView,
    ChannelIdsView,
    ChannelInlineUploadView,
    ChannelJoinView,
    ChannelListView,
    ChannelMemberDetailView,
    ChannelMembersView,
    ChannelProfileImageView,
    ChannelSharesView,
)
from origin.views.chat.channels_changed_views import ChannelsChangedView
from origin.views.chat.draft_views import ChatDraftListView, ChatDraftView
from origin.views.chat.huddle_views import (
    HuddleDismissView,
    HuddleJoinView,
    HuddleRingView,
    HuddleStayView,
    HuddleTogetherView,
    HuddleWebhookView,
    LiveHuddlesView,
)
from origin.views.chat.message_pin_views import ChannelMessagePinListView, MessagePinView
from origin.views.chat.message_views import (
    MessageAttachmentsView,
    MessageDetailView,
    MessagesAroundView,
    MessagesDeltaView,
    OlderMessagesView,
    ThreadMessagesDeltaView,
)
from origin.views.chat.personal_tag_views import (
    ChannelPersonalTagsView,
    PersonalTagDetailView,
    PersonalTagListView,
)
from origin.views.chat.pin_flag_views import (
    ChannelHideView,
    FlagListView,
    FlagView,
    MessageReminderListView,
    MessageReminderView,
    PinListView,
    PinView,
)
from origin.views.chat.pm_card_facets_views import PmCardFacetsView
from origin.views.chat.reaction_views_v3 import MessageReactionsView
from origin.views.chat.read_cursor_views import ChannelUnreadView, ReadCursorView
from origin.views.chat.search_views_v3 import SearchTeamMembersAndGroupsView
from origin.views.force_delete_views import (
    MessageForceDeleteView,
    MyMessagesForceDeleteView,
    NoteForceDeleteView,
    TaskCommentForceDeleteView,
    TaskForceDeleteView,
)
from origin.views.project.archive_views import (
    GroupChatArchiveView,
    GroupChatChangesView,
    GroupChatRestoreView,
)
from origin.views.task.task_card_views import TaskCardsView

urlpatterns = [
    # Channels
    path(
        "api/v3/channels/",
        ChannelListView.as_view(),
        name="v3_channel_list",
    ),
    path(
        "api/v3/channels/ids/",
        ChannelIdsView.as_view(),
        name="v3_channel_ids",
    ),
    path(
        "api/v3/channels/changed/",
        ChannelsChangedView.as_view(),
        name="v3_channels_changed",
    ),
    path(
        "api/v3/channels/directory/",
        ChannelDirectoryView.as_view(),
        name="v3_channel_directory",
    ),
    path(
        "api/v3/channels/deleted/",
        DeletedChannelListView.as_view(),
        name="v3_channel_deleted_list",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/",
        ChannelDetailView.as_view(),
        name="v3_channel_detail",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/archive/",
        GroupChatArchiveView.as_view(),
        name="v3_channel_archive",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/changes/",
        GroupChatChangesView.as_view(),
        name="v3_channel_changes",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/unarchive/",
        GroupChatRestoreView.as_view(),
        name="v3_channel_unarchive",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/restore/",
        ChannelRestoreView.as_view(),
        name="v3_channel_restore",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/members/",
        ChannelMembersView.as_view(),
        name="v3_channel_members",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/members/<uuid:user_id>/",
        ChannelMemberDetailView.as_view(),
        name="v3_channel_member_detail",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/shares/",
        ChannelSharesView.as_view(),
        name="v3_channel_shares",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/join/",
        ChannelJoinView.as_view(),
        name="v3_channel_join",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/huddle/join/",
        HuddleJoinView.as_view(),
        name="v3_huddle_join",
    ),
    path("api/v3/huddles/live/", LiveHuddlesView.as_view(), name="v3_huddles_live"),
    path(
        "api/v3/huddles/<uuid:huddle_id>/stay/",
        HuddleStayView.as_view(),
        name="v3_huddle_stay",
    ),
    path(
        "api/v3/huddles/<uuid:huddle_id>/ring/",
        HuddleRingView.as_view(),
        name="v3_huddle_ring",
    ),
    path(
        "api/v3/huddles/<uuid:huddle_id>/dismiss/",
        HuddleDismissView.as_view(),
        name="v3_huddle_dismiss",
    ),
    path(
        "api/v3/huddles/<uuid:huddle_id>/together/",
        HuddleTogetherView.as_view(),
        name="v3_huddle_together",
    ),
    path("api/v3/huddles/webhook/", HuddleWebhookView.as_view(), name="v3_huddle_webhook"),
    path(
        "api/v3/channels/<uuid:channel_id>/profile/image/",
        ChannelProfileImageView.as_view(),
        name="v3_channel_profile_image",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/uploads/",
        ChannelInlineUploadView.as_view(),
        name="v3_channel_inline_upload",
    ),
    # Messages
    path(
        "api/v3/channels/<uuid:channel_id>/messages/",
        MessagesDeltaView.as_view(),
        name="v3_messages_delta",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/threads/",
        ThreadMessagesDeltaView.as_view(),
        name="v3_thread_messages_delta",
    ),
    path(
        "api/v3/messages/<uuid:message_id>/",
        MessageDetailView.as_view(),
        name="v3_message_detail",
    ),
    # The live fields of the PM task and milestone cards
    path(
        "api/v3/tasks/cards/",
        TaskCardsView.as_view(),
        name="v3_task_cards",
    ),
    # Attachments
    path(
        "api/v3/messages/<uuid:message_id>/attachments/",
        MessageAttachmentsView.as_view(),
        name="v3_message_attachments",
    ),
    # Reactions
    path(
        "api/v3/messages/<uuid:message_id>/reactions/",
        MessageReactionsView.as_view(),
        name="v3_message_reactions",
    ),
    # Read cursor
    path(
        "api/v3/channels/<uuid:channel_id>/read_cursor/",
        ReadCursorView.as_view(),
        name="v3_read_cursor",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/unread/",
        ChannelUnreadView.as_view(),
        name="v3_channel_unread",
    ),
    # Pin / Flag
    path(
        "api/v3/channels/<uuid:channel_id>/hide/",
        ChannelHideView.as_view(),
        name="v3_channel_hide",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/pin/",
        PinView.as_view(),
        name="v3_channel_pin",
    ),
    path(
        "api/v3/messages/<uuid:message_id>/flag/",
        FlagView.as_view(),
        name="v3_message_flag",
    ),
    path(
        "api/v3/flags/",
        FlagListView.as_view(),
        name="v3_flag_list",
    ),
    path(
        "api/v3/pins/",
        PinListView.as_view(),
        name="v3_pin_list",
    ),
    # Messages pinned in a chat for everyone (not `channels/<id>/pin/`, a person's chat pin)
    path(
        "api/v3/channels/<uuid:channel_id>/message_pins/",
        ChannelMessagePinListView.as_view(),
        name="v3_channel_message_pins",
    ),
    path(
        "api/v3/messages/<uuid:message_id>/message_pin/",
        MessagePinView.as_view(),
        name="v3_message_pin",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/messages/older/",
        OlderMessagesView.as_view(),
        name="v3_channel_messages_older",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/messages/around/",
        MessagesAroundView.as_view(),
        name="v3_channel_messages_around",
    ),
    # The facts the project chat's filter reads for each task card (MIP-3053)
    path(
        "api/v3/channels/<uuid:channel_id>/card-facets/",
        PmCardFacetsView.as_view(),
        name="v3_channel_card_facets",
    ),
    # Message reminders ("remind me in 3 hours") — a flag with a time on it
    path(
        "api/v3/messages/<uuid:message_id>/reminder/",
        MessageReminderView.as_view(),
        name="v3_message_reminder",
    ),
    path(
        "api/v3/reminders/",
        MessageReminderListView.as_view(),
        name="v3_reminder_list",
    ),
    # Personal tags (per-user PRIVATE labels on GM channels)
    path(
        "api/v3/personal-tags/",
        PersonalTagListView.as_view(),
        name="v3_personal_tag_list",
    ),
    path(
        "api/v3/personal-tags/<int:tag_id>/",
        PersonalTagDetailView.as_view(),
        name="v3_personal_tag_detail",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/personal-tags/",
        ChannelPersonalTagsView.as_view(),
        name="v3_channel_personal_tags",
    ),
    # Activity feed
    path(
        "api/v3/activities/",
        ActivityListView.as_view(),
        name="v3_activity_list",
    ),
    path(
        "api/v3/activities/unread/",
        ActivityUnreadView.as_view(),
        name="v3_activity_unread",
    ),
    path(
        "api/v3/activities/<uuid:activity_id>/read/",
        ActivityReadView.as_view(),
        name="v3_activity_read",
    ),
    path(
        "api/v3/activities/read-all/",
        ActivityReadAllView.as_view(),
        name="v3_activity_read_all",
    ),
    path(
        "api/v3/activities/read-batch/",
        ActivityReadBatchView.as_view(),
        name="v3_activity_read_batch",
    ),
    path(
        "api/v3/activities/surface/",
        ActivitySurfaceView.as_view(),
        name="v3_activity_surface",
    ),
    path(
        "api/v3/activities/surface-comment/",
        ActivityCommentSurfaceView.as_view(),
        name="v3_activity_surface_comment",
    ),
    # Chat search (replaces legacy /api/v2/search/teamMembersAndGroups/)
    path(
        "api/v3/search/teamMembersAndGroups/",
        SearchTeamMembersAndGroupsView.as_view(),
        name="v3_search_team_members_and_groups",
    ),
    # Force delete (MIP-1584): immediate and irreversible, typed confirmation in the body.
    path(
        "api/v3/messages/<uuid:message_id>/force-delete/",
        MessageForceDeleteView.as_view(),
        name="v3_message_force_delete",
    ),
    path(
        "api/v3/channels/<uuid:channel_id>/my-messages/force-delete/",
        MyMessagesForceDeleteView.as_view(),
        name="v3_my_messages_force_delete",
    ),
    path(
        "api/v3/tasks/<int:task_id>/force-delete/",
        TaskForceDeleteView.as_view(),
        name="v3_task_force_delete",
    ),
    path(
        "api/v3/tasks/<int:task_id>/comments/<int:comment_id>/force-delete/",
        TaskCommentForceDeleteView.as_view(),
        name="v3_task_comment_force_delete",
    ),
    path(
        "api/v3/notes/<str:family>/<int:note_id>/force-delete/",
        NoteForceDeleteView.as_view(),
        name="v3_note_force_delete",
    ),
    # Your own chat drafts (MIP-3525); 404 while CHAT_DRAFTS_ENABLED is off.
    path("api/v3/chat/drafts/", ChatDraftListView.as_view(), name="v3_chat_drafts"),
    path("api/v3/chat/drafts/<uuid:draft_id>/", ChatDraftView.as_view(), name="v3_chat_draft"),
]
