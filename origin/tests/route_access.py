"""Access declaration for every routed DRF view (MIP-716).

`test_route_access` walks the URL resolver and fails on any routed view
missing from `REGISTRY`, so adding a route means adding a line here, in
the same PR, saying which of four kinds of check it has:

``public(reason)``
    Reachable without signing in. Must match the view's own
    `permission_classes` (an `AllowAny`, or none). The reason says what
    stops abuse — a signature, a single-use token, a throttle.

``signed_in(reason)``
    Any signed-in user, and nothing more is needed because the view
    touches no tenant data: a proxy to a third-party search, the build's
    feature flags.

``self_only(reason)``
    The caller's own rows only — their preferences, their to-dos, their
    keys. Every handler must refer to the caller (`request.user`), which
    is what scoping to them looks like; a handler that never does is a
    forgotten check.

``checked(*helpers)``
    Reads or changes something other people can see, so it goes through
    a membership, role or ownership check. Name the helpers. Every one
    named must be reachable from the view's handlers, and every handler
    must reach one of them (or, for a handler acting only on the caller's
    own rows beside the guarded ones, refer to the caller).

Name the *specific* helper (`_get_channel_for_user`, `can_access_task`)
rather than the most general one it calls, so that a reader of this file
can find the check.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Public:
    reason: str


@dataclass(frozen=True)
class SignedIn:
    reason: str


@dataclass(frozen=True)
class SelfOnly:
    reason: str


@dataclass(frozen=True)
class Checked:
    guards: tuple[str, ...]


def public(reason: str) -> Public:
    return Public(reason)


def signed_in(reason: str) -> SignedIn:
    return SignedIn(reason)


def self_only(reason: str) -> SelfOnly:
    return SelfOnly(reason)


def checked(*guards: str) -> Checked:
    return Checked(tuple(guards))


# Reasons shared by many rows.
_PREF = "the caller's own preference, read and written on request.user"
_OWN_ACTIVITY = "the caller's own activity feed (recipient=request.user)"
_OWN_TODO = "the caller's own to-do rows (user=request.user)"
_OWN_BILLING = "the caller's own billing account and Stripe session"
_OWN_AGENT = "the caller's own agent runs and sessions (user_id=request.user.id)"
_INBOX = "acts on an inbox item addressed to the caller (receiver=request.user)"


REGISTRY = {
    # views.common.report_block_views (MIP-3627): 404 for all while switched off.
    "origin.views.common.report_block_views.ReportsView": checked("readable_reports", "find_item"),
    "origin.views.common.report_block_views.ReportView": checked("readable_reports"),
    "origin.views.common.report_block_views.ReportAnswerView": checked("readable_reports"),
    "origin.views.common.report_block_views.ReportDeleteItemView": checked("readable_reports"),
    "origin.views.common.report_block_views.BlocksView": checked("visible_person"),
    "origin.views.common.report_block_views.BlockView": self_only(
        "the caller's own blocks (blocker=request.user)"
    ),
    "origin.views.common.report_block_views.AllowedWordsView": checked("managed_team"),
    "origin.views.common.report_block_views.AllowedWordView": checked("managed_team"),
    "origin.views.common.report_block_views.TextCheckView": checked("_takes_part_in"),
    # search_engine.agent_views
    # Huddles (MIP-3530): 404 for a chat the caller is not in, 404 for all while switched off.
    "origin.views.chat.huddle_views.HuddleJoinView": checked("is_chat_member"),
    "origin.views.chat.huddle_views.LiveHuddlesView": self_only(
        "only huddles of chats the caller is a member of (`chat_member_q` on request.user)"
    ),
    "origin.views.chat.huddle_views.HuddleDismissView": checked("dismiss"),
    "origin.views.chat.huddle_views.HuddleStayView": checked("with_allowed"),
    "origin.views.chat.huddle_views.HuddleTogetherView": checked("_is_in"),
    "origin.views.chat.huddle_views.HuddleRingView": checked("in_call"),
    "origin.views.chat.huddle_views.HuddleWebhookView": public(
        "LiveKit's signature over the raw body, verified with the API secret; an event writes "
        "only to the huddle its room is named after"
    ),
    # Force delete (MIP-1584): the caller must see the object (404 otherwise), then the service
    # applies the who-may rule (sender / creator / owner role) and answers 403.
    "origin.views.force_delete_views.MessageForceDeleteView": checked("is_chat_member"),
    "origin.views.force_delete_views.MyMessagesForceDeleteView": checked("is_chat_member"),
    "origin.views.force_delete_views.TaskForceDeleteView": checked("can_access_task"),
    "origin.views.force_delete_views.TaskCommentForceDeleteView": checked("can_access_task"),
    "origin.views.force_delete_views.NoteForceDeleteView": checked("get_effective_role"),
    "origin.search_engine.agent_views.AgentAskView": checked("participates_in_team"),
    "origin.search_engine.agent_views.AgentDecideView": self_only(
        "approves a paused run; the run's user_id must equal request.user.id"
    ),
    "origin.search_engine.credit_usage_views.CreditUsageView": self_only(
        "the caller's own AI credit ledger rows (user_id=request.user); the view takes no user id"
    ),
    "origin.search_engine.agent_views.AgentFeaturesView": self_only(
        "feature flags resolved for request.user"
    ),
    "origin.search_engine.agent_views.AgentModelsView": signed_in(
        "the model catalogue; the per-user choice comes from the caller's own preference"
    ),
    "origin.search_engine.agent_views.AgentRunFeedbackView": self_only(_OWN_AGENT),
    "origin.search_engine.agent_views.AgentSessionDetailView": self_only(_OWN_AGENT),
    "origin.search_engine.agent_views.AgentSessionPinView": self_only(_OWN_AGENT),
    "origin.search_engine.agent_views.AgentSessionsListView": self_only(_OWN_AGENT),
    "origin.search_engine.agent_views.AgentTaskSessionView": checked(
        "participates_in_team", "can_read"
    ),
    "origin.search_engine.agent_views.AgentStepUndoView": self_only(
        "undoes an approved write of the caller's own run (run.user_id must equal "
        "request.user.id; anyone else's, or no such step, is the same 404)"
    ),
    "origin.search_engine.agent_views.SharedAnswerDetailView": self_only(_OWN_AGENT),
    "origin.search_engine.agent_views.SharedAnswersView": self_only(_OWN_AGENT),
    "origin.search_engine.agent_views.AgentUsageView": self_only(
        "the caller's own usage and quota"
    ),
    "origin.search_engine.agent_views.NoteSummaryView": checked("fetch_note_for_agent"),
    "origin.search_engine.agent_views.ThreadSummaryView": checked(
        "fetch_thread_messages_for_agent"
    ),
    # search_engine.views
    "origin.search_engine.views.SearchView": checked("is_team_member"),
    # views.chat.activity_views_v3
    "origin.views.chat.activity_views_v3.ActivityCommentSurfaceView": checked(
        "is_live_team_member"
    ),
    "origin.views.chat.activity_views_v3.ActivityListView": self_only(_OWN_ACTIVITY),
    "origin.views.chat.activity_views_v3.ActivityUnreadView": self_only(
        "the caller's own unread activity (recipient=request.user); each item is re-checked "
        "against what they can open now"
    ),
    "origin.views.chat.activity_views_v3.ActivityReadAllView": self_only(_OWN_ACTIVITY),
    "origin.views.chat.activity_views_v3.ActivityReadBatchView": self_only(_OWN_ACTIVITY),
    "origin.views.chat.activity_views_v3.ActivityReadView": self_only(_OWN_ACTIVITY),
    "origin.views.chat.activity_views_v3.ActivitySurfaceView": checked("is_live_team_member"),
    # views.chat.channel_views
    "origin.views.chat.channel_restore_views.ChannelRestoreView": checked("restorable_channels_qs"),
    # Which of the caller's OWN chats changed since `since` (MIP-2734): a subset of `user_channels_qs`, ids only.
    "origin.views.chat.channels_changed_views.ChannelsChangedView": checked("user_channels_qs"),
    "origin.views.chat.channel_restore_views.DeletedChannelListView": checked(
        "restorable_channels_qs"
    ),
    "origin.views.chat.channel_views.ChannelDetailView": checked("_get_channel_for_user"),
    "origin.views.chat.channel_views.ChannelDirectoryView": checked(
        "require_team_member_or_response"
    ),
    "origin.views.chat.channel_views.ChannelInlineUploadView": checked("_get_channel_for_user"),
    "origin.views.chat.channel_views.ChannelJoinView": checked("require_team_member_or_response"),
    "origin.views.chat.channel_views.ChannelIdsView": checked("user_channels_qs"),
    "origin.views.chat.channel_views.ChannelListView": checked(
        "external_objects_by_type", "_manager_or_raise"
    ),
    "origin.views.chat.channel_views.ChannelMemberDetailView": checked("_get_channel_for_user"),
    "origin.views.chat.channel_views.ChannelMembersView": checked("_get_channel_for_user"),
    "origin.views.chat.channel_views.ChannelProfileImageView": checked("_get_channel_for_user"),
    "origin.views.chat.channel_views.ChannelSharesView": checked("_get_channel_for_user"),
    # views.chat.message_views
    "origin.views.chat.message_views.MessageAttachmentsView": checked("ChannelMember"),
    "origin.views.chat.message_views.MessageDetailView": checked("_fetch_for_user"),
    "origin.views.chat.message_views.MessagesAroundView": checked("_verify_member_or_404"),
    "origin.views.chat.message_views.OlderMessagesView": checked("_verify_member_or_404"),
    "origin.views.chat.message_views.MessagesDeltaView": checked("_verify_member_or_404"),
    "origin.views.chat.message_views.ThreadMessagesDeltaView": checked("_verify_member_or_404"),
    # views.chat.personal_tag_views
    "origin.views.chat.personal_tag_views.ChannelPersonalTagsView": checked(
        "_get_channel_for_user"
    ),
    "origin.views.chat.personal_tag_views.PersonalTagDetailView": checked("_get_owned"),
    "origin.views.chat.personal_tag_views.PersonalTagListView": self_only("the caller's own tags"),
    # views.chat.message_pin_views
    "origin.views.chat.message_pin_views.ChannelMessagePinListView": checked(
        "_verify_member_or_404"
    ),
    "origin.views.chat.message_pin_views.MessagePinView": checked("_verify_message_member"),
    # views.chat.pm_card_facets_views
    "origin.views.chat.pm_card_facets_views.PmCardFacetsView": checked("_verify_member_or_404"),
    # views.chat.pin_flag_views
    "origin.views.chat.draft_views.ChatDraftListView": self_only(
        "the caller's own drafts (user_id=request.user); the request names no chat or person"
    ),
    "origin.views.chat.draft_views.ChatDraftView": self_only(
        "discards the caller's own draft: looked up by id and request.user together"
    ),
    "origin.views.chat.pin_flag_views.FlagListView": self_only("the caller's own flags"),
    "origin.views.chat.pin_flag_views.FlagView": checked("_verify_message_member"),
    "origin.views.chat.pin_flag_views.MessageReminderListView": self_only(
        "the caller's own reminders"
    ),
    "origin.views.chat.pin_flag_views.MessageReminderView": checked("_verify_message_member"),
    "origin.views.chat.pin_flag_views.PinListView": self_only(
        "pins in channels the caller is a member of"
    ),
    "origin.views.chat.pin_flag_views.PinView": checked("_verify_member_or_404"),
    "origin.views.chat.pin_flag_views.ChannelHideView": checked("_verify_member_or_404"),
    # views.chat.reaction_views_v3
    "origin.views.chat.reaction_views_v3.MessageReactionsView": checked("_verify_message_member"),
    # views.chat.read_cursor_views
    "origin.views.chat.read_cursor_views.ChannelUnreadView": checked("_verify_member_or_404"),
    "origin.views.chat.read_cursor_views.ReadCursorView": checked("_verify_member_or_404"),
    # views.chat.search_views_v3
    "origin.views.chat.search_views_v3.SearchTeamMembersAndGroupsView": checked(
        "require_team_member_or_response"
    ),
    # views.chat.todo_views
    "origin.views.chat.todo_views.ToDoCategoryDetailView": checked("_get_owned"),
    "origin.views.chat.todo_views.ToDoCategoryListView": self_only(_OWN_TODO),
    "origin.views.chat.todo_views.ToDoGroupListView": self_only(_OWN_TODO),
    "origin.views.chat.todo_views.ToDoItemDetailView": checked("_get_owned_item"),
    "origin.views.chat.todo_views.ToDoItemListView": self_only(_OWN_TODO),
    "origin.views.chat.todo_views.ToDoItemReminderListView": self_only(_OWN_TODO),
    "origin.views.chat.todo_views.ToDoItemReminderView": checked("_get_owned_item"),
    "origin.views.chat.todo_views.ToDoScheduleClaimView": checked("_get_owned"),
    "origin.views.chat.todo_views.ToDoScheduleDetailView": checked("_get_owned"),
    "origin.views.chat.todo_views.ToDoScheduleListView": self_only(_OWN_TODO),
    # views.common.api_key_views
    "origin.views.common.api_key_views.ApiKeyDetailView": self_only(
        "ApiKey filtered on user=request.user"
    ),
    "origin.views.common.api_key_views.ApiKeyResumeView": self_only(
        "ApiKey filtered on user=request.user (MIP-2259)"
    ),
    "origin.views.common.api_key_views.ApiKeyListCreateView": checked("is_team_member"),
    "origin.views.common.api_key_views.TeamApiKeyDetailView": checked("_managed_team"),
    "origin.views.common.api_key_views.TeamApiKeyListView": checked("_managed_team"),
    # views.common.mcp_consent_views (MIP-1077)
    "origin.views.common.mcp_consent_views.McpConsentContextView": checked("_teams_of"),
    "origin.views.common.mcp_consent_views.McpConsentDecisionView": checked("_teams_of"),
    # views.common.agent_work_views (MIP-1613): team membership, then the task and note read rules
    "origin.views.common.agent_work_views.AgentWorkView": checked(
        "require_team_member_or_response"
    ),
    # views.common.agent_board_views (MIP-4201): team membership, then only the caller's own apps'
    # work on tasks the caller may open
    "origin.views.common.agent_board_views.AgentBoardView": checked(
        "require_team_member_or_response"
    ),
    # views.common.first_steps_views (MIP-4187): team membership, then only the caller's own rows.
    "origin.views.common.first_steps_views.FirstStepsView": checked(
        "require_team_member_or_response"
    ),
    # views.common.agent_track_record_views (MIP-2834): team membership, then only the caller's own
    # app rows and call log
    "origin.views.common.agent_track_record_views.AgentTrackRecordView": self_only(
        "the caller's own apps' changes (actor/user = request.user in the service)"
    ),
    # views.common.mcp_connection_views (MIP-1079)
    "origin.views.common.mcp_connection_views.McpConnectionListView": self_only(
        "the caller's own connected apps (user=request.user on every query)"
    ),
    "origin.views.common.mcp_connection_views.McpConnectionQuietView": self_only(
        "the caller's own connections and own agent writes (actor/editor/user = request.user)"
    ),
    "origin.views.common.mcp_connection_views.TeamMcpConnectionDetailView": checked(
        "_managed_team"
    ),
    "origin.views.common.mcp_connection_views.TeamMcpConnectionListView": checked("_managed_team"),
    "origin.views.common.mcp_connection_views.McpConnectionResumeView": self_only(
        "the caller's own connected app: looked up by id AND user=request.user (MIP-2259)"
    ),
    "origin.views.common.mcp_connection_views.McpConnectionDetailView": self_only(
        "the caller's own connected app: looked up by id AND user=request.user, "
        "anything else is a 404"
    ),
    # views.common.briefing_today_views (MIP-1005, MIP-1696): the member comes from the token, the
    # team is checked with require_team_member_or_response, and the briefing reads only what that
    # member may open (LabelAccess, readable_chats_qs, live project membership)
    "origin.views.common.briefing_today_views.BriefingTodayView": self_only(
        "the caller's own briefing (a ToolContext built from request.user; the briefing's own "
        "access rules decide what is listed)"
    ),
    "origin.views.common.briefing_today_views.BriefingTodayNextView": self_only(
        "the second part of the caller's own briefing (MIP-3854): the same checks and the same "
        "access rules as BriefingTodayView"
    ),
    # views.common.memory_views (MIP-1088): the member comes from the token, the team is checked
    # with require_team_member_or_response, and every query in the services filters on the
    # member (and team); no call takes a user id
    "origin.views.common.memory_views.MemoryOverviewView": self_only(
        "the caller's own stored data and corrections (user on every query, in the service)"
    ),
    "origin.views.common.memory_views.MemoryTopView": self_only(
        "the caller's own ranking (a ToolContext built from request.user)"
    ),
    "origin.views.common.memory_views.MemoryMarkView": self_only(
        "the caller's own mark on a task they can open (LabelAccess, user and team on the row)"
    ),
    "origin.views.common.memory_views.MemoryTuningView": self_only(
        "the caller's own tuning (user and team on the row)"
    ),
    "origin.views.common.memory_views.MemoryForgetView": self_only(
        "deletes only the caller's rows (filter on request.user.id in the service)"
    ),
    # views.common.schedule_views (MIP-1150): every call builds its context from request.user
    # and the service filters on user AND team; someone else's id is the same 404
    "origin.views.common.schedule_views.ScheduleListView": self_only(
        "the caller's own schedules (user and team on every query, in the service)"
    ),
    "origin.views.common.schedule_views.ScheduleDetailView": self_only(
        "the caller's own schedule: looked up by id AND user AND team, anything else is a 404"
    ),
    "origin.views.common.schedule_views.ScheduleDashboardsView": self_only(
        "own dashboard schedules by user AND team (the caller must be a live member of the team); "
        "another member's dashboard appears only when `may_read_note` lets the caller read its note"
    ),
    "origin.views.common.schedule_views.ScheduleRunView": self_only(
        "the caller's own schedule: looked up by id AND user AND team, anything else is a 404"
    ),
    # views.common.skill_views (MIP-2040): a skill is read through `get_readable` (owner, team
    # member who is not a guest, or any signed-in user for a published public skill) and changed
    # through `get_owned` (owner who is still on the team); anyone else gets the same 404 as a
    # missing id. Lists and creates check team membership.
    "origin.views.common.skill_views.SkillListView": checked("is_team_member"),
    "origin.views.common.skill_views.SkillImportView": checked("is_team_member"),
    # MIP-2210: the live name check; team members only, and it consults only the caller's own
    # skills, the team's shared names and the public names (never someone's private skill).
    "origin.views.common.skill_views.SkillNameCheckView": checked("is_team_member"),
    # MIP-2211: the skill tag catalog. A list by team checks membership and shows only the caller's
    # own tags; a list by skill needs edit rights on that skill and shows its OWNER's catalog, read
    # only for a co-editor.
    "origin.views.common.skill_views.SkillTagListView": checked("is_team_member", "get_editable"),
    "origin.views.common.skill_views.SkillTagDetailView": self_only(
        "the caller's own tag (owner = request.user) in a team they still belong to; anything else is a 404"
    ),
    # MIP-2198: the effort levels for the caller's own provider and plan ceiling; no skill or team data.
    "origin.views.common.skill_views.SkillEffortLevelsView": self_only(
        "the caller's own plan ceiling and model provider (request.user); no skill or team data"
    ),
    "origin.views.common.skill_views.SkillDetailView": checked("get_readable", "get_owned"),
    "origin.views.common.skill_views.SkillVersionListView": checked("get_readable"),
    "origin.views.common.skill_views.SkillVersionDetailView": checked("get_readable"),
    "origin.views.common.skill_views.SkillPublishView": checked("get_editable"),
    # MIP-2043: the owner adds and removes co-editors (`get_owned`); the team owner hides a team
    # skill (`set_hidden` reads through `get_readable` and checks `is_team_owner`).
    "origin.views.common.skill_views.SkillEditorsView": checked("get_readable", "get_owned"),
    "origin.views.common.skill_views.SkillEditorDetailView": checked("get_readable"),
    "origin.views.common.skill_views.SkillHideView": checked("get_readable", "is_team_owner"),
    "origin.views.common.skill_views.SkillCopyView": checked("get_readable"),
    "origin.views.common.skill_views.SkillInstallView": checked("get_readable"),
    "origin.views.common.skill_views.SkillStarView": checked("get_readable"),
    # MIP-2192: the update diff reads through `get_readable` and the caller's own install row; the
    # run card and its confirm resolve the skill by the same rules as a run (`run.resolve`).
    "origin.views.common.skill_views.SkillUpdateDiffView": checked("get_readable"),
    "origin.views.common.skill_views.SkillRunCardView": checked("get_readable"),
    "origin.views.common.skill_views.SkillConfirmView": checked("get_readable"),
    "origin.views.common.skill_views.SkillExportView": checked("get_readable"),
    # MIP-2044: a report is filed on a skill the caller can READ (and not their own); the takedown
    # is the operator's (`is_staff`), and anyone else gets the same 404 as an unknown skill.
    "origin.views.common.skill_views.SkillReportView": checked("get_readable"),
    "origin.views.common.skill_views.SkillTakedownView": checked("require_operator"),
    # MIP-2047, the Hub: the directory lists PUBLIC, active skills (`hub.directory` filters on both
    # on every request), which any signed-in user may read; the profile is the caller's own; the
    # checklist is the owner's and the co-editors'.
    "origin.views.common.skill_views.SkillHubView": signed_in(
        "public active skills only, filtered in `hub.directory`; throttled per account"
    ),
    "origin.views.common.skill_views.SkillHubTagsView": signed_in(
        "the tags of public active skills, counts only"
    ),
    "origin.views.common.skill_views.SkillProfileView": self_only(
        "the caller's own public profile (request.user)"
    ),
    "origin.views.common.skill_views.SkillPublishCheckView": checked("get_editable"),
    # views.common.inbox_ai_views (MIP-1209): the item is looked up by id AND receiver=request.user
    # and not deleted; anything else (someone else's, deleted, not an AI item) is the same 404
    "origin.views.common.inbox_ai_views.InboxAiSourceView": self_only(
        "the caller's own Inbox item: looked up by id AND receiver=request.user, else a 404"
    ),
    "origin.views.common.inbox_ai_views.InboxAiOffView": self_only(
        "the caller's own Inbox item: looked up by id AND receiver=request.user, else a 404"
    ),
    "origin.views.common.inbox_ai_views.InboxAiOnView": self_only(
        "the caller's own Inbox item: looked up by id AND receiver=request.user, else a 404"
    ),
    # views.common.contact_views (MIP-1261)
    "origin.views.common.contact_views.ContactView": public(
        "anonymous contact form; mails support and stores nothing; ContactIpThrottle per IP and "
        "ContactEmailThrottle per sender address, both failing closed"
    ),
    # views.common.auth_views
    "origin.views.common.auth_views.CookieTokenRefreshView": public(
        "exchanges the HttpOnly refresh cookie for a new access token; the cookie is the credential"
    ),
    "origin.views.common.auth_views.CustomTokenObtainPairView": public(
        "sign-in; SignInBurstThrottle + SignInSustainedThrottle per IP"
    ),
    "origin.views.common.mfa_views.SignInMfaView": public(
        "second step of sign-in: a signed five-minute pending token plus a code; per-account lock "
        "after five wrong codes, MfaSignIn{Burst,Sustained}Throttle per IP"
    ),
    "origin.views.common.mfa_views.MfaStatusView": self_only("the caller's own two-factor status"),
    "origin.views.common.mfa_views.MfaSetupView": self_only(
        "the caller's own two-factor setup; needs the password"
    ),
    "origin.views.common.mfa_views.MfaEnableView": self_only(
        "confirms the caller's own two-factor setup with a code"
    ),
    "origin.views.common.mfa_views.MfaDisableView": self_only(
        "turns off the caller's own two-factor; needs the password"
    ),
    "origin.views.common.passkey_views.PasskeyListView": self_only("the caller's own passkeys"),
    "origin.views.common.passkey_views.PasskeyDetailView": self_only(
        "renames or removes one of the caller's own passkeys; another person's id is a 404; "
        "a removal answers with the caller's own remaining credential ids"
    ),
    "origin.views.common.passkey_views.PasskeyConfirmView": self_only(
        "re-enables one of the caller's own paused passkeys, behind the typed password"
    ),
    "origin.views.common.passkey_views.PasskeyRegisterOptionsView": self_only(
        "adds a sign-in method to the caller's own account, behind the password or a fresh sign-in"
    ),
    "origin.views.common.passkey_views.PasskeyRegisterVerifyView": self_only(
        "stores a passkey on the caller's own account, against a challenge issued to them"
    ),
    "origin.views.common.passkey_signin_views.PasskeySignInOptionsView": public(
        "a sign-in challenge; names no account; PasskeySignIn{Burst,Sustained}Throttle per IP"
    ),
    "origin.views.common.passkey_signin_views.PasskeySignInVerifyView": public(
        "sign-in: a signed answer to a one-use challenge is the credential; throttled per IP"
    ),
    "origin.views.common.passkey_signin_views.PasskeySecondStepOptionsView": public(
        "second step of sign-in: needs the signed five-minute pending token; throttled per IP"
    ),
    "origin.views.common.passkey_signin_views.PasskeySecondStepView": public(
        "second step of sign-in: the pending token plus a passkey of that same account; "
        "per-account lock, throttled per IP"
    ),
    "origin.views.common.passkey_signin_views.PasskeyReauthOptionsView": self_only(
        "a challenge for the caller's own passkeys"
    ),
    "origin.views.common.passkey_signin_views.ConfirmPasskeyView": self_only(
        "confirms the caller with one of their own passkeys"
    ),
    "origin.views.common.mfa_views.MfaRecoveryCodesView": self_only(
        "replaces the caller's own recovery codes; needs the password"
    ),
    "origin.views.common.auth_views.DemoSignInView": public(
        "creates a throwaway demo tenant; DemoSignInThrottle per IP"
    ),
    "origin.views.common.auth_views.DemoWorkspaceView": self_only(
        "the caller's own demo team only: TeamMaster filtered by owner=request.user, is_demo"
    ),
    "origin.views.common.auth_views.LogoutView": public(
        "clears the caller's own auth cookies; must work with an expired access token"
    ),
    "origin.views.common.auth_views.PasswordResetConfirmView": public(
        "single-use 256-bit reset token, hashed and short-lived; PasswordResetConfirmThrottle"
    ),
    "origin.views.common.auth_views.PasswordResetRequestView": public(
        "answers 200 whether or not the email exists; PasswordResetRequestThrottle"
    ),
    "origin.views.common.auth_views.ResendVerificationView": public(
        "enumeration-safe 200; ResendVerificationThrottle"
    ),
    "origin.views.common.auth_views.UserInfoView": self_only("the caller's own profile"),
    "origin.views.common.auth_views.UserViewSet": public("signup, create-only; SignUpThrottle"),
    "origin.views.common.auth_views.VerifyEmailSignInView": public(
        "single-use verification token; a session only with the sign-up's HttpOnly secret"
    ),
    "origin.views.common.auth_views.VerifyEmailView": public(
        "single-use signed verification token"
    ),
    # views.common.billing_views
    "origin.views.common.billing_views.BillingCheckoutView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.BillingConfigView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.BillingCreditPackCheckoutView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.BillingCreditPacksView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.BillingPlansView": public(
        "the static price list shown on the marketing page"
    ),
    "origin.views.common.billing_views.BillingPortalView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.BillingRefreshView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.BillingSubscriptionView": self_only(_OWN_BILLING),
    "origin.views.common.billing_views.StripeWebhookView": public(
        "Stripe signature verified against STRIPE_WEBHOOK_SECRET before anything is read"
    ),
    "origin.views.common.billing_views.TeamBillingCheckoutView": checked("_owned_team_or_error"),
    "origin.views.common.billing_views.TeamBillingConfigView": self_only(
        "teams filtered on owner=request.user"
    ),
    "origin.views.common.billing_views.TeamBillingPortalView": checked("_owned_team_or_error"),
    # views.common.calendar_views
    "origin.views.common.calendar_views.CalendarEventDetailView": self_only(
        "the caller's own calendars, through their own OAuth token"
    ),
    "origin.views.common.calendar_views.CalendarEventsAggregateView": self_only(
        "the caller's own calendars, through their own OAuth token"
    ),
    "origin.views.common.calendar_views.CalendarEventsView": self_only(
        "the caller's own calendars, through their own OAuth token"
    ),
    "origin.views.common.calendar_views.CalendarListView": self_only(
        "the caller's own calendars, through their own OAuth token"
    ),
    # views.common.bootstrap_views
    "origin.views.common.bootstrap_views.BootstrapView": signed_in(
        "reads nothing itself: runs each listed endpoint's own view, with that view's checks"
    ),
    # views.common.changes_views
    "origin.views.common.changes_views.ChangesView": checked("team_standing", "is_project_member"),
    # views.common.client_perf_views
    "origin.views.common.client_perf_views.ClientPerfView": signed_in(
        "logs the caller's own interaction timings; reads and writes no workspace data"
    ),
    # views.common.gif_views
    "origin.views.common.gif_views.GifSearchView": signed_in(
        "proxies a GIPHY search; no workspace data"
    ),
    # views.common.github_app_webhook_views
    "origin.views.common.github_app_webhook_views.GithubAppWebhookView": public(
        "HMAC signature verified against the GitHub App's webhook secret; the tenant is the "
        "stored installation-to-team link, never the payload"
    ),
    # views.common.github_views
    "origin.views.common.github_views.GithubAccessibleReposView": self_only(
        "repos visible to the caller's own GitHub token"
    ),
    "origin.views.common.github_views.GithubBranchesForTaskView": checked("readable_tasks_q"),
    "origin.views.common.github_views.GithubMyPullsView": self_only(
        "pull requests visible to the caller's own GitHub token"
    ),
    "origin.views.common.github_views.GithubPullDetailView": self_only(
        "fetched with the caller's own GitHub token, so GitHub enforces repo access"
    ),
    "origin.views.common.github_views.GithubPullsForTaskView": checked("readable_tasks_q"),
    "origin.views.common.github_views.GithubPullsForTasksView": checked("readable_tasks_q"),
    # views.common.health_views
    "origin.views.common.health_views.AlertingHealthView": public(
        "outside probe of the alert cron; 404 without the OPS_HEALTH_TOKEN bearer, "
        "and only a status, an age and a count with it"
    ),
    "origin.views.common.health_views.HealthView": public(
        "liveness probe for the platform; returns no data"
    ),
    "origin.views.common.health_views.ExternalCronHeartbeatView": public(
        "a cron outside Django reports its run; its own bearer token, 404 without it, and only "
        "a name in ops_alerts.EXTERNAL_CRONS is accepted"
    ),
    "origin.views.common.file_purge_views.FilePurgeTriggerView": public(
        "the file-purge cron asks for a run; its own bearer token (FILE_PURGE_TRIGGER_TOKEN), 404 without it, "
        "and FILE_PURGE_MODE on this service decides what the run does"
    ),
    # views.common.inbox_views
    "origin.views.common.inbox_views.GrantNoteAccessFromInboxView": checked("get_explicit_role"),
    "origin.views.common.inbox_views.InboxItemForJoinGMRequestView": checked("is_team_member"),
    "origin.views.common.inbox_views.InboxItemForJoinProjectRequestView": checked("is_team_member"),
    "origin.views.common.inbox_views.InboxItemForJoinTeamRequestView": self_only(
        "files a request from the caller; the team owner approves it"
    ),
    "origin.views.common.inbox_views.InboxItemForNoteAccessRequestView": checked(
        "get_effective_role"
    ),
    "origin.views.common.inbox_views.InboxItemView": checked("is_team_member"),
    "origin.views.common.inbox_views.InboxMarkReadView": checked("is_team_member"),
    "origin.views.common.inbox_views.JoinGMFromInboxView": self_only(_INBOX),
    # views.common.mention_group_views
    "origin.views.common.mention_group_link_views.MentionGroupLinkView": checked("is_team_member"),
    "origin.views.common.mention_group_link_views.MentionGroupLinkReconfirmView": checked(
        "is_team_member"
    ),
    "origin.views.common.mention_group_link_views.MentionGroupPreviewView": checked(
        "is_team_member"
    ),
    "origin.views.common.mention_group_views.MentionGroupMembersView": checked("is_team_member"),
    "origin.views.common.mention_group_views.MentionGroupResolveView": self_only(
        "groups narrowed to teams the caller belongs to (TeamMembers attendee=request.user)"
    ),
    "origin.views.common.mention_group_views.MentionGroupRolesView": checked("is_team_member"),
    "origin.views.common.mention_group_views.MentionGroupView": checked("is_team_member"),
    # views.common.notification_views
    "origin.views.common.notification_views.AppLinkView": self_only(
        "the caller's own browser and app, in their own settings"
    ),
    "origin.views.common.notification_views.NotificationPreferenceView": self_only(_PREF),
    "origin.views.common.notification_views.PresenceAppView": self_only(
        "marks and reads the caller's own devices"
    ),
    "origin.views.common.notification_views.PresenceAudienceView": checked(
        "host_team_ids_for_user"
    ),
    "origin.views.common.notification_views.PresenceHeartbeatView": self_only(
        "marks the caller's own presence"
    ),
    "origin.views.common.notification_views.PushSubscriptionView": self_only(
        "the caller's own Web Push subscriptions"
    ),
    # views.common.oauth_views
    "origin.views.common.oauth_views.IntegrationsDisconnectAccountView": self_only(
        "ConnectedAccount filtered on user=request.user"
    ),
    "origin.views.common.oauth_views.IntegrationsDisconnectView": self_only(
        "ConnectedAccount filtered on user=request.user"
    ),
    "origin.views.common.oauth_views.IntegrationsListView": self_only(
        "the caller's own connected accounts"
    ),
    "origin.views.common.oauth_views.OAuthCallbackView": public(
        "the provider redirects here; the signed state parameter binds it to the user who started the flow"
    ),
    "origin.views.common.oauth_views.OAuthInitiateView": public(
        "starts a provider sign-in; issues the signed state the callback checks"
    ),
    "origin.views.common.oauth_views.SignInProvidersView": public(
        "which switchable sign-in buttons to show; the same answer for every caller; "
        "SignInProvidersThrottle per IP"
    ),
    # views.common.app_session_views (MIP-3484; 404 until APP_SESSION_ENABLED; not for browsers)
    "origin.views.common.app_session_views.AppPasswordView": public(
        "sign-in: the password is the credential, with the web's checks and limits"
    ),
    "origin.views.common.app_session_views.AppMfaView": public(
        "sign-in, second step: the pending token of the password step plus a code; per-account lock"
    ),
    "origin.views.common.app_session_views.AppPasskeyOptionsView": public(
        "a sign-in challenge; names no account and lists no passkey"
    ),
    "origin.views.common.app_session_views.AppPasskeyVerifyView": public(
        "sign-in: the passkey's signature is the credential"
    ),
    "origin.views.common.app_session_views.AppSecondStepOptionsView": public(
        "second step: needs the pending token of the password step"
    ),
    "origin.views.common.app_session_views.AppSecondStepView": public(
        "second step: the pending token plus that person's own passkey"
    ),
    "origin.views.common.app_push_views.AppPushView": self_only(
        "the registration of the caller's own app session (AppSession filtered on user=request.user)"
    ),
    "origin.views.common.app_push_views.AppPushReplyView": public(
        "the signed pass of one notification to one registered phone: writes one message as its "
        "person, through chat_messages.send_message; ends with the registration"
    ),
    "origin.views.common.app_push_views.AppPushRingView": public(
        "the signed pass of one call to one registered phone, for two minutes: says whether it still "
        "rings, or declines it as its person; ends with the registration"
    ),
    "origin.views.common.app_session_views.AppSessionRenewView": public(
        "the renewal token is the credential; works once, a used one ends the session"
    ),
    "origin.views.common.app_session_views.AppSessionEndView": public(
        "sign-out: ends only the session its renewal token belongs to"
    ),
    # views.common.app_version_views (MIP-3562)
    "origin.views.common.app_version_views.AppVersionsView": public(
        "the lowest app versions from the settings, no user data; AppVersionsThrottle per IP"
    ),
    # views.common.signed_in_phones_views (MIP-3538; 404 until APP_SESSION_ENABLED)
    "origin.views.common.signed_in_phones_views.SignedInPhonesView": self_only(
        "lists the caller's own signed-in phones, or signs all of them out"
    ),
    "origin.views.common.signed_in_phones_views.SignedInPhoneView": self_only(
        "signs out one of the caller's own phones; another person's id is a 404"
    ),
    # views.common.app_apple_views (MIP-3489; 404 until Apple sign-in is on; not for browsers)
    "origin.views.common.app_apple_views.AppleNonceView": public(
        "a single-use nonce for Apple's sheet; names no account"
    ),
    "origin.views.common.app_apple_views.AppleSignInView": public(
        "sign-in: Apple's signed identity token and code are the credential"
    ),
    "origin.views.common.app_apple_views.AppleCreateView": public(
        "a new account: needs the single-use token held for a verified Apple sign-in"
    ),
    "origin.views.common.ai_consent_views.AiConsentView": self_only(
        "reads and writes the caller's own answer about AI (AiConsent of request.user)"
    ),
    # views.common.app_signin_views (MIP-3495; 404 until APP_BROWSER_SIGNIN_ENABLED)
    "origin.views.common.app_signin_views.AppSignInStartView": public(
        "starts a sign-in for an app on a fixed list; needs its PKCE challenge or a signed ticket; "
        "throttled per IP"
    ),
    "origin.views.common.app_signin_views.AppSignInReturnAddressView": public(
        "one fixed address or null, the same for everyone (MIP-4061); throttled per IP"
    ),
    "origin.views.common.app_signin_views.AppSignInPendingView": public(
        "what this browser is asked: named by its own httpOnly cookie; same-site only; throttled"
    ),
    "origin.views.common.app_signin_views.AppSignInDecisionView": public(
        "the answer to that question: the same cookie plus the id that was shown; throttled per IP"
    ),
    "origin.views.common.app_signin_views.AppSignInExchangeView": public(
        "sign-in: a one-time code plus the PKCE verifier is the credential; throttled per IP"
    ),
    "origin.views.common.app_signin_views.AppConnectStartView": checked("resolve_link_team"),
    "origin.views.common.app_signin_views.AppConnectFinishView": self_only(
        "attaches a provider account to the caller, who must be the one who started; the team of a "
        "GitHub App connect is checked again when it is linked"
    ),
    # views.common.ownership_claim_views
    "origin.views.common.ownership_claim_views.TeamOwnershipClaimFinalizeView": self_only(
        "the claim's own requester or approver, checked against request.user in ownership_claim"
    ),
    "origin.views.common.ownership_claim_views.TeamOwnershipClaimRequestView": self_only(
        "files a claim by the caller"
    ),
    "origin.views.common.ownership_claim_views.TeamOwnershipClaimRespondView": self_only(
        "only the claim's addressee may answer, checked against request.user in ownership_claim"
    ),
    "origin.views.common.ownership_claim_views.TeamOwnershipClaimStatusView": self_only(
        "claims the caller filed or was asked to answer"
    ),
    # views.common.runtime_config_views
    "origin.views.common.runtime_config_views.RuntimeConfigView": signed_in(
        "the build's feature flags, the same for every user"
    ),
    # views.common.security_event_views
    "origin.views.common.security_event_views.MySecurityEventListView": self_only(
        "lists only rows where the caller is the actor, or a team-less row that names "
        "the caller's own account; nothing in the request names whose rows to read"
    ),
    "origin.views.common.security_event_views.TeamSecurityEventListView": checked("_owned_team"),
    "origin.views.common.team_agent_use_views.TeamAgentUseView": checked("_owned_team"),
    "origin.views.common.team_storage_views.TeamStorageUsageView": checked("_owned_team"),
    # views.common.team_connection_views
    "origin.views.common.team_connection_views.CrossTeamNoticeView": checked("is_team_member"),
    "origin.views.common.team_connection_views.ExternalShareObjectView": checked("is_team_member"),
    "origin.views.common.team_connection_views.ExternalShareParticipantsView": checked(
        "_is_manager", "is_team_member", "_manager_or_raise"
    ),
    "origin.views.common.team_connection_views.ExternalShareRespondView": checked(
        "_manager_or_raise"
    ),
    "origin.views.common.team_connection_views.ExternalShareRevokeView": checked("_is_manager"),
    "origin.views.common.team_connection_views.ExternalShareView": checked(
        "require_team_member_or_response", "_manager_or_raise"
    ),
    "origin.views.common.team_connection_views.TeamConnectionRespondView": checked(
        "_manager_or_raise"
    ),
    "origin.views.common.team_connection_views.TeamConnectionRevokeView": checked("_is_manager"),
    "origin.views.common.team_connection_views.TeamConnectionView": checked(
        "require_team_member_or_response", "_manager_or_raise"
    ),
    # views.common.team_emoji_views
    "origin.views.common.team_emoji_views.DefaultEmojiPicturesView": signed_in(
        "the built-in emoji are every team's (team=NULL rows); it takes no id and reads nothing"
        " of a team or a person"
    ),
    "origin.views.common.team_emoji_views.TeamEmojiView": checked(
        "require_team_member_or_response"
    ),
    # views.common.team_views
    "origin.views.common.team_views.CheckTeamExistsView": signed_in(
        "join-by-id looks a team up before you belong to it; a non-member gets only the join"
        " card (name, contact address, image) for a UUID they already hold"
    ),
    "origin.views.common.team_views.GetMyTeamsView": checked("shell_visible_user_ids"),
    "origin.views.common.team_views.GetTeamMemberInfoView": checked(
        "require_team_member_or_response"
    ),
    "origin.views.common.team_views.GetTeamMembersView": checked("is_team_member"),
    "origin.views.common.team_views.InviteAcceptView": self_only(
        "adds the caller only; accept_invite requires their email to match the invite"
    ),
    "origin.views.common.team_views.InvitePreviewView": public(
        "bearer of a 256-bit invite token, looked up by hash; InvitePreviewThrottle per IP"
    ),
    "origin.views.common.team_views.InviteTeamMembersView": checked("can_manage"),
    "origin.views.common.team_views.JoinTeamFromInboxView": self_only(_INBOX),
    "origin.views.common.team_views.LeaveTeamView": self_only(
        "removes the caller's own membership"
    ),
    "origin.views.common.team_views.TeamMasterView": checked("can_manage"),
    "origin.views.common.team_views.TeamStartView": self_only(
        "makes the caller's own first workspace, once, and only when they have no team history"
    ),
    "origin.views.common.team_views.RemoveTeamMemberView": checked("can_remove_member"),
    "origin.views.common.sample_data_views.SampleDataView": checked("_require_team_owner"),
    "origin.views.common.slack_import_views.SlackImportPreviewView": checked("_team_for_import"),
    "origin.views.common.slack_import_views.SlackImportRunsView": checked("_team_for_import"),
    "origin.views.common.slack_import_views.SlackImportUndoView": checked("_team_for_import"),
    "origin.views.common.slack_import_views.SlackImportView": checked("_team_for_import"),
    "origin.views.common.team_views.TeamInviteListView": checked("can_manage"),
    "origin.views.common.team_views.TeamInviteRevokeView": checked("can_manage"),
    "origin.views.common.team_views.TeamJoinRequestsView": self_only(
        "files a request from the caller and lists only theirs; the team owner approves it, and"
        " the caller gets the team's name for a UUID they already hold, as from the join card"
    ),
    "origin.views.common.team_views.TeamMemberRoleView": checked("can_manage"),
    "origin.views.common.team_views.TeamMembersView": checked("is_team_member"),
    "origin.views.common.team_views.TeamProfileImageView": checked("can_manage"),
    # views.common.user_views
    "origin.views.common.recent_auth_views.ConfirmPasswordView": self_only(
        "checks the caller's own password and answers a short-lived token for them alone"
    ),
    "origin.views.common.user_views.AccountDeletionView": self_only(
        "deletes the caller's own account"
    ),
    "origin.views.common.user_views.AccountExportView": self_only(
        "exports the caller's own account data"
    ),
    "origin.views.common.user_views.AutoCloseOnPrMergePreferenceView": self_only(_PREF),
    "origin.views.common.user_views.AutoSyncTasksToCalendarPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.CalendarSyncBackfillView": self_only(
        "syncs the caller's own tasks to their own calendar"
    ),
    "origin.views.common.user_views.ContentLengthPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.LanguagePreferenceView": self_only(_PREF),
    "origin.views.common.user_views.LlmModelPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.MemberEventsPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.ShareAnswersPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.SpotlightWebSearchPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.TimezonePreferenceView": self_only(_PREF),
    "origin.views.common.user_views.UiSettingsPreferenceView": self_only(_PREF),
    "origin.views.common.user_views.UserProfileImageView": self_only("the caller's own avatar"),
    "origin.views.common.user_views.UserProfileView": self_only("the caller's own profile fields"),
    # views.common.webhook_views
    "origin.views.common.webhook_views.WebhookDetailView": checked("is_team_member"),
    "origin.views.common.webhook_views.WebhookListCreateView": checked("is_team_member"),
    # views.note.chat_note_views
    "origin.views.note.chat_note_views.AllChatNoteMetaView": checked("_accessible_chat_note_ids"),
    "origin.views.note.chat_note_views.AllChatNotesView": checked("_accessible_chat_note_ids"),
    "origin.views.note.chat_note_views.ChatNoteAttachmentView": checked("require_write_role"),
    "origin.views.note.chat_note_views.ChatNoteMasterView": checked(
        "readable_note_ids", "require_write_role", "validate_request_user"
    ),
    "origin.views.note.chat_note_views.ChatNoteMoveView": checked("require_write_role"),
    "origin.views.note.chat_note_views.ChatSubNotesView": checked("get_effective_role"),
    "origin.views.note.chat_note_views.SingleChatNoteView": checked("require_read_role"),
    # views.note.collab_access_views
    "origin.views.note.collab_access_views.CollabAccessCheckBatchView": checked("can_access_task"),
    "origin.views.note.collab_access_views.CollabAccessCheckView": checked("can_access_task"),
    # views.note.favorite_note_views
    "origin.views.note.favorite_note_views.AllFavoriteNotesMetaView": checked("readable_note_ids"),
    "origin.views.note.favorite_note_views.CheckNoteFavoriteView": checked("validate_request_user"),
    "origin.views.note.favorite_note_views.NoteFolderFavoriteView": checked(
        "can_see_folder", "validate_request_user"
    ),
    "origin.views.note.favorite_note_views.NoteFavoriteView": checked(
        "validate_request_user", "get_effective_role"
    ),
    # views.note.html_note_views (MIP-2214): the saved page, under the note's own read ACL
    "origin.views.note.html_note_views.HtmlNoteView": checked("require_read_role"),
    # (MIP-2228) the viewer's frame URL: the note's read ACL, then a signed 10-minute token
    "origin.views.note.html_note_views.HtmlNoteFrameView": checked("require_read_role"),
    # (MIP-2228) the page itself, in a sandboxed frame that has no credentials by design
    "origin.views.note.html_note_views.HtmlNotePageView": public(
        "bearer of a signed token for one note revision (10 minutes, minted only after the note's "
        "read ACL); header CSP sandbox, no cookie; HtmlNotePageThrottle per IP"
    ),
    # (MIP-2215) the web import of a .html file: team membership, then the MCP save tool's own checks
    "origin.views.note.html_note_views.HtmlNoteImportView": checked(
        "require_team_member_or_response"
    ),
    # (MIP-4188) Markdown to note blocks and back: what is sent is converted and answered
    "origin.views.note.note_markdown_views.NoteMarkdownView": signed_in(
        "a pure conversion of the request's own text; nothing is read or stored; "
        "NoteMarkdownThrottle per user"
    ),
    # views.note.note_decision_views (MIP-4234)
    "origin.views.note.note_decision_views.NoteDecisionListView": checked("is_live_team_member"),
    # views.note.note_folder_tag_views
    "origin.views.note.note_folder_tag_views.NoteFolderTagLinkView": checked("get_folder_role"),
    "origin.views.note.note_folder_tag_views.NoteFolderTagView": checked(
        "_can_edit_vocabulary", "is_live_team_member"
    ),
    # views.note.note_tag_views (MIP-3276)
    "origin.views.note.note_tag_views.NoteTagLinkView": checked("require_write_role"),
    "origin.views.note.note_tag_views.NoteTagLinksView": checked("is_team_member"),
    "origin.views.note.note_tag_views.NoteTagView": checked(
        "_can_edit_vocabulary", "is_live_team_member"
    ),
    # views.note.note_template_views
    "origin.views.note.note_template_views.NoteTemplateView": checked(
        "is_team_member", "_can_modify", "get_folder_role"
    ),
    # views.note.note_role_views
    "origin.views.note.note_role_views.NoteRoleCheckView": checked("get_effective_role"),
    "origin.views.note.note_role_views.NoteRoleListView": checked("get_effective_role"),
    "origin.views.note.note_role_views.NoteRoleView": checked("get_explicit_role"),
    "origin.views.note.note_role_views.SharedPersonalNoteMetaView": checked(
        "validate_request_user"
    ),
    # views.note.note_version_views
    "origin.views.note.note_version_views.NoteVersionDetailView": checked("require_read_role"),
    "origin.views.note.note_version_views.NoteVersionListView": checked("require_read_role"),
    "origin.views.note.note_version_views.NoteVersionRestoreView": checked("require_write_role"),
    # views.note.personal_note_folder_views
    "origin.views.note.personal_note_folder_views.PersonalNoteFolderView": checked(
        "_get_owned_folder", "validate_request_user"
    ),
    "origin.views.note.personal_note_folder_views.PersonalNoteMoveView": checked("get_folder_role"),
    # views.note.personal_note_views
    "origin.views.note.personal_note_views.AllPersonalNoteMetaView": checked(
        "validate_request_user"
    ),
    "origin.views.note.personal_note_views.AllPersonalNotesView": checked("validate_request_user"),
    "origin.views.note.personal_note_views.PersonalNoteAttachmentView": checked(
        "require_write_role"
    ),
    "origin.views.note.personal_note_views.PersonalNoteMasterView": checked(
        "require_write_role", "get_folder_role"
    ),
    "origin.views.note.personal_note_views.SinglePersonalNoteView": checked("require_read_role"),
    # views.note.recent_note_views
    "origin.views.note.recent_note_views.AllRecentNotesMetaView": checked("readable_note_ids"),
    "origin.views.note.recent_note_views.RecordNoteOpenView": checked("get_effective_role"),
    # views.note.task_note_views
    "origin.views.note.task_note_views.AllTaskNoteMetaView": checked("_accessible_task_notes_q"),
    "origin.views.note.task_note_views.AllTaskNotesView": checked("_accessible_task_note_ids"),
    "origin.views.note.task_note_views.SingleTaskNoteView": checked("require_read_role"),
    "origin.views.note.task_note_views.TaskNoteAttachmentView": checked("require_write_role"),
    "origin.views.note.task_note_views.TaskNoteMasterView": checked(
        "require_write_role", "can_access_task", "validate_request_user"
    ),
    "origin.views.note.task_note_views.TaskNoteMoveView": checked("require_write_role"),
    # views.note.team_note_folder_views
    "origin.views.note.team_note_folder_views.TeamNoteFolderMemberView": checked("get_folder_role"),
    "origin.views.note.team_note_folder_views.TeamNoteFolderView": checked(
        "get_folder_role", "readable_team_folder_roles"
    ),
    "origin.views.note.team_note_folder_views.TeamNoteMetaView": checked(
        "readable_team_folder_roles"
    ),
    # views.project.prj_views
    "origin.views.project.prj_views.CheckProjectExistsView": checked(
        "require_team_member_or_response"
    ),
    "origin.views.project.prj_views.FirstProjectView": checked("require_team_member_or_response"),
    "origin.views.project.prj_views.JoinProjectFromInboxView": self_only(_INBOX),
    "origin.views.project.prj_views.JoinProjectView": checked("is_project_member"),
    "origin.views.project.prj_views.LeaveProjectView": self_only(
        "removes the caller's own membership; attendee_id must equal request.user.id"
    ),
    "origin.views.project.prj_views.ProjectCustomFieldsView": checked(
        "_load_project_for_mutation", "_is_member"
    ),
    "origin.views.project.prj_views.ProjectLabelAssignmentView": checked(
        "_require_project_manager"
    ),
    "origin.views.project.prj_views.ProjectLabelsView": checked(
        "_require_project_manager", "require_team_member_or_response"
    ),
    "origin.views.project.archive_views.ProjectArchiveView": checked(
        "_owned_project", "is_project_member"
    ),
    "origin.views.project.archive_views.ProjectRestoreView": checked(
        "_owned_project", "is_project_member"
    ),
    "origin.views.project.archive_views.GroupChatArchiveView": checked("_owned_group_chat"),
    "origin.views.project.archive_views.GroupChatRestoreView": checked("_owned_group_chat"),
    "origin.views.project.archive_views.GroupChatChangesView": checked("_member_group_chat"),
    "origin.views.project.prj_views.ProjectMasterView": checked(
        "require_project_member_or_response",
        "require_team_member_or_response",
        "can_manage",
        "is_project_member",
    ),
    "origin.views.project.prj_views.ProjectMemberRoleView": checked("can_manage"),
    "origin.views.project.prj_views.RemoveProjectMemberView": checked("can_manage"),
    "origin.views.project.prj_views.ProjectMembersView": checked(
        "require_project_member_or_response"
    ),
    "origin.views.project.prj_views.ProjectProfileImageView": checked("can_manage"),
    "origin.views.project.prj_views.ProjectSavedTaskFilterView": checked("_is_member"),
    "origin.views.project.prj_views.ProjectTagsView": checked("require_project_member_or_response"),
    "origin.views.project.automation_views.AutomationRuleDetailView": checked("_project"),
    "origin.views.project.automation_views.AutomationRuleDryRunView": checked("_project"),
    "origin.views.project.automation_views.AutomationIncomingRulesView": checked("_project"),
    "origin.views.project.automation_views.AutomationRuleListView": checked("_project"),
    "origin.views.project.automation_views.AutomationRuleOrderView": checked("_project"),
    "origin.views.project.automation_views.AutomationRuleRunsView": checked("_project"),
    "origin.views.project.change_views.ProjectChangesView": checked(
        "require_project_member_or_response"
    ),
    "origin.views.project.prj_views.ProjectStatusActionDetailView": checked("_project"),
    "origin.views.project.prj_views.ProjectStatusActionListView": checked("_project"),
    "origin.views.project.prj_views.ProjectStatusDetailView": checked("_project"),
    "origin.views.project.prj_views.ProjectStatusListView": checked("_project"),
    "origin.views.project.prj_views.ProjectTaskFieldRulesView": checked("_is_member", "can_manage"),
    "origin.views.project.prj_views.ProjectTaskTemplateView": checked("_is_member"),
    "origin.views.project.prj_views.ProjectTemplateDefaultsView": checked("_is_member"),
    "origin.views.project.prj_views.ProjectsView": checked("team_standing"),
    # views.public.mcp.html_upload (MIP-3440): a one-time token made by `upload_html_note` for one
    # member, team, credential and target; the MCP's own gate and the save tool's checks then run
    "origin.views.public.mcp.html_upload.HtmlUploadView": checked("is_team_member"),
    # views.public.mcp.views
    "origin.views.public.mcp.views.McpView": checked("is_team_member"),
    # views.public.secret_scanning_views
    "origin.views.public.secret_scanning_views.SecretScanningView": public(
        "GitHub's ECDSA signature over the raw body, verified against its published keys before "
        "anything is parsed; per-address throttle"
    ),
    # views.public.openapi
    "origin.views.public.openapi.OpenApiSchemaView": public(
        "the public API's schema document; no data"
    ),
    # views.public.v1_views
    "origin.views.public.v1_views.MeView": self_only(
        "the key owner's own identity and the key's own scope"
    ),
    "origin.views.public.v1_views.ProjectListView": checked("is_team_member"),
    "origin.views.public.v1_views.TaskDetailView": checked("can_access_task"),
    "origin.views.public.v1_views.TaskListCreateView": checked(
        "is_team_member", "is_project_member"
    ),
    # views.task.milestone_views
    "origin.views.task.conversion_views.ConvertMilestoneToTaskView": checked("is_project_member"),
    "origin.views.task.conversion_views.ConvertTaskToMilestoneView": checked(
        "can_access_task", "is_project_member"
    ),
    "origin.views.task.milestone_favorite_views.MilestoneFavoriteListView": checked(
        "is_project_member"
    ),
    "origin.views.task.milestone_favorite_views.MilestoneFavoriteOpenedView": self_only(
        "touches only the caller's own favorite row"
    ),
    "origin.views.task.milestone_favorite_views.MilestoneFavoriteView": checked(
        "can_see_milestone"
    ),
    "origin.views.task.milestone_views.MilestoneAssigneesView": checked("is_project_member"),
    "origin.views.task.milestone_views.MilestoneFolderListView": checked("is_project_member"),
    "origin.views.task.milestone_views.MilestoneFolderView": checked("is_project_member"),
    "origin.views.task.milestone_views.MilestoneView": checked(
        "is_project_member", "can_access_task"
    ),
    "origin.views.task.milestone_views.ProjectMilestonesView": checked("is_project_member"),
    # views.task.search_views
    "origin.views.task.search_views.GetSearchTeamTasksView": checked("is_project_member"),
    "origin.views.task.search_views.GetTaskByDisplayIdView": checked("reachable_project_ids"),
    # The chat's task cards (MIP-2484): each task named is one `task_reader_pairs` allows;
    # milestone fields also need the caller on the project.
    "origin.views.task.task_card_views.TaskCardsView": checked("task_reader_pairs"),
    "origin.views.task.task_query_search_views.SearchTasksView": checked(
        "reachable_project_ids", "is_project_member"
    ),
    # views.task.sprint_views
    "origin.views.task.sprint_views.ProjectSprintsView": checked("is_project_member"),
    "origin.views.task.sprint_views.SprintConfigView": checked("is_project_member"),
    "origin.views.task.sprint_views.SprintView": checked("is_project_member"),
    # views.task.task_activity_views
    "origin.views.task.task_activity_views.MilestoneBurndownView": checked("task_reader_pairs"),
    "origin.views.task.task_activity_views.TaskActivityListView": checked("can_access_task"),
    "origin.views.task.task_activity_views.TaskBodyRestoreView": checked("can_access_task"),
    "origin.views.task.task_activity_views.TaskVelocityView": checked("task_reader_pairs"),
    "origin.views.task.task_change_reads_views.TaskChangeReadsView": checked("can_access_task"),
    "origin.views.task.task_presence_views.TaskAgentPresenceView": checked("readable_tasks_q"),
    "origin.views.task.task_repeat_views.TaskRepeatView": checked("can_access_task"),
    "origin.views.task.task_title_hint_views.TaskTitleHintView": checked("is_project_member"),
    "origin.views.task.tidy_views.TaskNotSameView": checked("can_access_task"),
    # MIP-4100: `services.tidy_fix` runs `can_access_task` on every task it touches; Undo's token
    # is signed and bound to the person who pressed.
    "origin.views.task.tidy_views.TaskSameAsView": checked("tidy_fix"),
    "origin.views.task.tidy_views.TidyCardView": checked("is_project_member"),
    "origin.views.task.tidy_views.TidyDateView": checked("tidy_fix"),
    "origin.views.task.tidy_views.TidyFixView": checked("tidy_fix"),
    "origin.views.task.tidy_views.TidyPlacesView": checked("tidy_fix"),
    "origin.views.task.tidy_views.TidyUndoView": checked("tidy_fix"),
    # views.task.task_delivery_views
    "origin.views.task.task_ai_ask_views.TaskAiAsksView": checked("can_access_task"),
    "origin.views.task.task_ai_ask_views.TaskAiAskActView": checked("can_access_task"),
    # A note the caller may read, or a task they can open (MIP-4343).
    "origin.views.task.task_ai_ask_views.CommentAiAsksView": checked("_target"),
    # The caller's own asks in a chat they are in (MIP-4344).
    "origin.views.task.task_ai_ask_views.ChatAiAsksView": checked("_chat"),
    "origin.views.task.task_questions_views.OpenTaskQuestionsView": self_only(
        "only the caller's own open questions (decider = request.user)"
    ),
    "origin.views.task.task_questions_views.TaskQuestionsOfTaskView": checked(
        "is_live_team_member", "task_acl_user_ids"
    ),
    "origin.views.task.task_question_answer_views.AnswerTaskQuestionView": checked(
        "is_live_team_member", "task_acl_user_ids"
    ),
    "origin.views.task.task_delivery_views.TaskDeliveryListView": checked("can_access_task"),
    # views.task.task_progress_views (MIP-1365): project membership, not can_access_task
    "origin.views.task.task_export_views.TaskExportView": checked("is_project_member"),
    "origin.views.task.task_import_views.TaskImportPreviewView": checked("is_project_member"),
    "origin.views.task.task_import_views.TaskImportRunsView": checked("is_project_member"),
    "origin.views.task.task_import_views.TaskImportUndoView": checked("is_project_member"),
    "origin.views.task.task_import_views.TaskImportView": checked("is_project_member"),
    "origin.views.task.task_progress_views.TaskProgressListView": checked("is_project_member"),
    "origin.views.task.task_recent_views.RecentTasksView": checked("visible_recents"),
    "origin.views.task.task_reminder_views.TaskReminderListView": self_only(
        "the caller's own pending task reminders (user=request.user)"
    ),
    "origin.views.task.task_reminder_views.TaskReminderView": checked("can_access_task"),
    "origin.views.task.task_recent_views.RecordTaskOpenView": checked("can_open"),
    # views.task.task_views
    "origin.views.task.task_views.ChildTaskView": checked("is_project_member"),
    "origin.views.task.task_views.GetMyAssignedTasksView": checked("is_team_member"),
    "origin.views.task.task_views.GetProjectTasksView": checked("is_project_member"),
    "origin.views.task.task_views.GetTaskByThreadIdView": checked("readable_tasks_q"),
    "origin.views.task.task_views.GetTaskView": checked("can_access_task"),
    "origin.views.task.task_views.GetTeamTasksPageView": checked("require_team_member_or_response"),
    "origin.views.task.task_views.GetTeamTasksView": checked("require_team_member_or_response"),
    "origin.views.task.task_views.TaskAttachmentsView": checked("can_access_task"),
    "origin.views.task.task_views.TaskBodyAttachmentView": checked("can_access_task"),
    "origin.views.task.task_views.TaskCommentMentionView": checked(
        "can_access_task", "_own_comment"
    ),
    "origin.views.task.task_views.TaskCommentReactionView": checked("can_access_task"),
    "origin.views.task.task_views.TaskCommentsView": checked("can_access_task"),
    "origin.views.task.task_views.TaskDependencyBatchListView": checked("_openable_task_q"),
    "origin.views.task.task_views.TaskDependencyView": checked("can_access_task"),
    "origin.views.task.task_views.TaskMasterView": checked("can_access_task"),
    "origin.views.task.task_views.TaskMetaView": checked("reachable_project_ids"),
    # views.utils.extract_page_title_view
    "origin.views.utils.extract_page_title_view.PageTitleView": signed_in(
        "fetches a public page title through the SSRF-guarded fetcher (MIP-717); PageTitleThrottle"
    ),
}
