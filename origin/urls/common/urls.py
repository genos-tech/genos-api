from anymail.webhooks.resend import ResendTrackingWebhookView
from django.urls import path

from origin.views.common.agent_board_views import AgentBoardView
from origin.views.common.agent_track_record_views import AgentTrackRecordView
from origin.views.common.agent_work_views import AgentWorkView
from origin.views.common.ai_consent_views import AiConsentView
from origin.views.common.api_key_views import (
    ApiKeyDetailView,
    ApiKeyListCreateView,
    ApiKeyResumeView,
    TeamApiKeyDetailView,
    TeamApiKeyListView,
)
from origin.views.common.app_apple_views import (
    AppleCreateView,
    AppleNonceView,
    AppleSignInView,
)
from origin.views.common.app_push_views import AppPushReplyView, AppPushRingView, AppPushView
from origin.views.common.app_session_views import (
    AppMfaView,
    AppPasskeyOptionsView,
    AppPasskeyVerifyView,
    AppPasswordView,
    AppSecondStepOptionsView,
    AppSecondStepView,
    AppSessionEndView,
    AppSessionRenewView,
)
from origin.views.common.app_signin_views import (
    AppConnectFinishView,
    AppConnectStartView,
    AppSignInDecisionView,
    AppSignInExchangeView,
    AppSignInPendingView,
    AppSignInReturnAddressView,
    AppSignInStartView,
)
from origin.views.common.app_version_views import AppVersionsView
from origin.views.common.auth_views import *
from origin.views.common.billing_views import (
    BillingCheckoutView,
    BillingConfigView,
    BillingCreditPackCheckoutView,
    BillingCreditPacksView,
    BillingPlansView,
    BillingPortalView,
    BillingRefreshView,
    BillingSubscriptionView,
    StripeWebhookView,
    TeamBillingCheckoutView,
    TeamBillingConfigView,
    TeamBillingPortalView,
)
from origin.views.common.bootstrap_views import BootstrapView
from origin.views.common.briefing_today_views import (
    BriefingTodayNextView,
    BriefingTodayView,
)
from origin.views.common.calendar_views import (
    CalendarEventDetailView,
    CalendarEventsAggregateView,
    CalendarEventsView,
    CalendarListView,
)
from origin.views.common.changes_views import ChangesView
from origin.views.common.client_perf_views import ClientPerfView
from origin.views.common.contact_views import ContactView
from origin.views.common.email_unsubscribe_views import email_unsubscribe
from origin.views.common.file_purge_views import FilePurgeTriggerView
from origin.views.common.first_steps_views import FirstStepsView
from origin.views.common.gif_views import GifSearchView
from origin.views.common.github_app_webhook_views import GithubAppWebhookView
from origin.views.common.github_views import (
    GithubAccessibleReposView,
    GithubBranchesForTaskView,
    GithubMyPullsView,
    GithubPullDetailView,
    GithubPullsForTasksView,
    GithubPullsForTaskView,
)
from origin.views.common.health_views import (
    AlertingHealthView,
    ExternalCronHeartbeatView,
    HealthView,
)
from origin.views.common.inbox_ai_views import (
    InboxAiOffView,
    InboxAiOnView,
    InboxAiSourceView,
)
from origin.views.common.inbox_views import *
from origin.views.common.mcp_connection_views import (
    McpConnectionDetailView,
    McpConnectionListView,
    McpConnectionQuietView,
    McpConnectionResumeView,
    TeamMcpConnectionDetailView,
    TeamMcpConnectionListView,
)
from origin.views.common.mcp_consent_views import McpConsentContextView, McpConsentDecisionView
from origin.views.common.memory_views import (
    MemoryForgetView,
    MemoryMarkView,
    MemoryOverviewView,
    MemoryTopView,
    MemoryTuningView,
)
from origin.views.common.mention_group_link_views import (
    MentionGroupLinkReconfirmView,
    MentionGroupLinkView,
    MentionGroupPreviewView,
)
from origin.views.common.mention_group_views import (
    MentionGroupMembersView,
    MentionGroupResolveView,
    MentionGroupRolesView,
    MentionGroupView,
)
from origin.views.common.mfa_views import (
    MfaDisableView,
    MfaEnableView,
    MfaRecoveryCodesView,
    MfaSetupView,
    MfaStatusView,
    SignInMfaView,
)
from origin.views.common.notification_views import (
    AppLinkView,
    NotificationPreferenceView,
    PresenceAppView,
    PresenceAudienceView,
    PresenceHeartbeatView,
    PushSubscriptionView,
)
from origin.views.common.oauth_views import (
    IntegrationsDisconnectAccountView,
    IntegrationsDisconnectView,
    IntegrationsListView,
    OAuthCallbackView,
    OAuthInitiateView,
    SignInProvidersView,
)
from origin.views.common.ownership_claim_views import (
    TeamOwnershipClaimFinalizeView,
    TeamOwnershipClaimRequestView,
    TeamOwnershipClaimRespondView,
    TeamOwnershipClaimStatusView,
)
from origin.views.common.passkey_signin_views import (
    ConfirmPasskeyView,
    PasskeyReauthOptionsView,
    PasskeySecondStepOptionsView,
    PasskeySecondStepView,
    PasskeySignInOptionsView,
    PasskeySignInVerifyView,
)
from origin.views.common.passkey_views import (
    PasskeyConfirmView,
    PasskeyDetailView,
    PasskeyListView,
    PasskeyRegisterOptionsView,
    PasskeyRegisterVerifyView,
)
from origin.views.common.recent_auth_views import ConfirmPasswordView
from origin.views.common.report_block_views import (
    AllowedWordsView,
    AllowedWordView,
    BlocksView,
    BlockView,
    ReportAnswerView,
    ReportDeleteItemView,
    ReportsView,
    ReportView,
    TextCheckView,
)
from origin.views.common.runtime_config_views import RuntimeConfigView
from origin.views.common.sample_data_views import SampleDataView
from origin.views.common.schedule_views import (
    ScheduleDashboardsView,
    ScheduleDetailView,
    ScheduleListView,
    ScheduleRunView,
)
from origin.views.common.security_event_views import (
    MySecurityEventListView,
    TeamSecurityEventListView,
)
from origin.views.common.signed_in_phones_views import SignedInPhonesView, SignedInPhoneView
from origin.views.common.skill_views import (
    SkillConfirmView,
    SkillCopyView,
    SkillDetailView,
    SkillEditorDetailView,
    SkillEditorsView,
    SkillEffortLevelsView,
    SkillExportView,
    SkillHideView,
    SkillHubTagsView,
    SkillHubView,
    SkillImportView,
    SkillInstallView,
    SkillListView,
    SkillNameCheckView,
    SkillProfileView,
    SkillPublishCheckView,
    SkillPublishView,
    SkillReportView,
    SkillRunCardView,
    SkillStarView,
    SkillTagDetailView,
    SkillTagListView,
    SkillTakedownView,
    SkillUpdateDiffView,
    SkillVersionDetailView,
    SkillVersionListView,
)
from origin.views.common.slack_import_views import (
    SlackImportPreviewView,
    SlackImportRunsView,
    SlackImportUndoView,
    SlackImportView,
)
from origin.views.common.team_agent_use_views import TeamAgentUseView
from origin.views.common.team_connection_views import (
    CrossTeamNoticeView,
    ExternalShareObjectView,
    ExternalShareParticipantsView,
    ExternalShareRespondView,
    ExternalShareRevokeView,
    ExternalShareView,
    TeamConnectionRespondView,
    TeamConnectionRevokeView,
    TeamConnectionView,
)
from origin.views.common.team_emoji_views import DefaultEmojiPicturesView, TeamEmojiView
from origin.views.common.team_storage_views import TeamStorageUsageView
from origin.views.common.team_views import *
from origin.views.common.user_views import *
from origin.views.common.webhook_views import WebhookDetailView, WebhookListCreateView
from origin.views.utils.extract_page_title_view import PageTitleView

user_list = UserViewSet.as_view({"post": "create"})

urlpatterns = [
    # Deploy-readiness probe (Railway healthcheckPath). Unauthenticated.
    path("api/v2/health/", HealthView.as_view(), name="health"),
    # The outside probe's check on the alert pipeline (MIP-772). Bearer
    # OPS_HEALTH_TOKEN, else 404.
    path("api/v2/health/alerting/", AlertingHealthView.as_view(), name="health_alerting"),
    # A cron that runs outside Django reports its runs here (MIP-1858). Bearer
    # EXTERNAL_CRON_HEARTBEAT_TOKEN and a name in ops_alerts.EXTERNAL_CRONS, else 404.
    path("api/v2/health/cron/<str:name>/", ExternalCronHeartbeatView.as_view(), name="health_cron"),
    # The `file-purge` cron asks this service to run the file-deleting purges (MIP-2281): a
    # FILE_PURGE_TRIGGER_TOKEN bearer token, else 404. The work runs in a child process, never here.
    path(
        "api/v2/internal/file-purge/",
        FilePurgeTriggerView.as_view(),
        name="internal_file_purge",
    ),
    # Public contact form (MIP-1261): mailed to support, not stored.
    path("api/v2/contact/", ContactView.as_view(), name="contact"),
    # User
    path("api/v2/user/signup/", user_list, name="signup"),
    path("api/v2/user/signin/", CustomTokenObtainPairView.as_view(), name="token_obtain_pair"),
    path("api/v2/user/signin/mfa/", SignInMfaView.as_view(), name="signin_mfa"),
    path(
        "api/v2/user/signin/providers/",
        SignInProvidersView.as_view(),
        name="signin_providers",
    ),
    path(
        "api/v2/user/signin/passkey/options/",
        PasskeySignInOptionsView.as_view(),
        name="signin_passkey_options",
    ),
    path(
        "api/v2/user/signin/passkey/verify/",
        PasskeySignInVerifyView.as_view(),
        name="signin_passkey_verify",
    ),
    path(
        "api/v2/user/signin/mfa/passkey/options/",
        PasskeySecondStepOptionsView.as_view(),
        name="signin_mfa_passkey_options",
    ),
    path(
        "api/v2/user/signin/mfa/passkey/",
        PasskeySecondStepView.as_view(),
        name="signin_mfa_passkey",
    ),
    path(
        "api/v2/user/passkeys/reauth/options/",
        PasskeyReauthOptionsView.as_view(),
        name="passkey_reauth_options",
    ),
    path("api/v2/user/confirm-passkey/", ConfirmPasskeyView.as_view(), name="confirm_passkey"),
    path("api/v2/user/passkeys/", PasskeyListView.as_view(), name="passkey_list"),
    path(
        "api/v2/user/passkeys/<uuid:passkey_id>/",
        PasskeyDetailView.as_view(),
        name="passkey_detail",
    ),
    path(
        "api/v2/user/passkeys/<uuid:passkey_id>/confirm/",
        PasskeyConfirmView.as_view(),
        name="passkey_confirm",
    ),
    path(
        "api/v2/user/passkeys/register/options/",
        PasskeyRegisterOptionsView.as_view(),
        name="passkey_register_options",
    ),
    path(
        "api/v2/user/passkeys/register/verify/",
        PasskeyRegisterVerifyView.as_view(),
        name="passkey_register_verify",
    ),
    path("api/v2/user/mfa/", MfaStatusView.as_view(), name="mfa_status"),
    path("api/v2/user/mfa/setup/", MfaSetupView.as_view(), name="mfa_setup"),
    path("api/v2/user/mfa/enable/", MfaEnableView.as_view(), name="mfa_enable"),
    path("api/v2/user/mfa/disable/", MfaDisableView.as_view(), name="mfa_disable"),
    path(
        "api/v2/user/mfa/recovery-codes/", MfaRecoveryCodesView.as_view(), name="mfa_recovery_codes"
    ),
    path("api/v2/user/signin/refresh/", CookieTokenRefreshView.as_view(), name="token_refresh"),
    path("api/v2/user/demo/", DemoSignInView.as_view(), name="demo_signin"),
    path("api/v2/user/demo/workspace/", DemoWorkspaceView.as_view(), name="demo_workspace"),
    path("api/v2/user/signout/", LogoutView.as_view(), name="signout"),
    path(
        "api/v2/user/password-reset/request/",
        PasswordResetRequestView.as_view(),
        name="password_reset_request",
    ),
    path(
        "api/v2/user/password-reset/confirm/",
        PasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "api/v2/user/verify-email/",
        VerifyEmailView.as_view(),
        name="verify_email",
    ),
    path(
        "api/v2/user/verify-email/signin/",
        VerifyEmailSignInView.as_view(),
        name="verify_email_sign_in",
    ),
    path(
        "api/v2/user/verify-email/resend/",
        ResendVerificationView.as_view(),
        name="resend_verification",
    ),
    # The phone app's own session (MIP-3484). 404 while APP_SESSION_ENABLED is off.
    path("api/v2/app/session/password/", AppPasswordView.as_view(), name="app_session_password"),
    path("api/v2/app/session/mfa/", AppMfaView.as_view(), name="app_session_mfa"),
    path(
        "api/v2/app/session/passkey/options/",
        AppPasskeyOptionsView.as_view(),
        name="app_session_passkey_options",
    ),
    path(
        "api/v2/app/session/passkey/verify/",
        AppPasskeyVerifyView.as_view(),
        name="app_session_passkey_verify",
    ),
    path(
        "api/v2/app/session/mfa/passkey/options/",
        AppSecondStepOptionsView.as_view(),
        name="app_session_mfa_passkey_options",
    ),
    path(
        "api/v2/app/session/mfa/passkey/",
        AppSecondStepView.as_view(),
        name="app_session_mfa_passkey",
    ),
    # The person's own signed-in phones, in Settings > Security (MIP-3538).
    path("api/v2/user/app-sessions/", SignedInPhonesView.as_view(), name="signed_in_phones"),
    path(
        "api/v2/user/app-sessions/<uuid:session_id>/",
        SignedInPhoneView.as_view(),
        name="signed_in_phone",
    ),
    # The lowest app version that still works (MIP-3562). Public.
    path("api/v2/app/versions/", AppVersionsView.as_view(), name="app_versions"),
    path("api/v2/ai-consent/", AiConsentView.as_view(), name="ai_consent"),
    path(
        "api/v2/app/session/apple/nonce/",
        AppleNonceView.as_view(),
        name="app_session_apple_nonce",
    ),
    path("api/v2/app/session/apple/", AppleSignInView.as_view(), name="app_session_apple"),
    path(
        "api/v2/app/session/apple/create/",
        AppleCreateView.as_view(),
        name="app_session_apple_create",
    ),
    path("api/v2/app/session/renew/", AppSessionRenewView.as_view(), name="app_session_renew"),
    path("api/v2/app/session/end/", AppSessionEndView.as_view(), name="app_session_end"),
    # OAuth + Integrations
    # Sign-in for the phone and desktop apps through the normal browser (MIP-3495).
    # 404 while APP_BROWSER_SIGNIN_ENABLED is off.
    path(
        "api/v2/oauth/app/return-address/",
        AppSignInReturnAddressView.as_view(),
        name="app_signin_return_address",
    ),
    path(
        "api/v2/oauth/app/pending/",
        AppSignInPendingView.as_view(),
        name="app_signin_pending",
    ),
    path(
        "api/v2/oauth/app/decision/",
        AppSignInDecisionView.as_view(),
        name="app_signin_decision",
    ),
    path(
        "api/v2/oauth/app/exchange/",
        AppSignInExchangeView.as_view(),
        name="app_signin_exchange",
    ),
    path(
        "api/v2/oauth/app/connect/finish/",
        AppConnectFinishView.as_view(),
        name="app_connect_finish",
    ),
    path(
        "api/v2/oauth/app/<str:provider_name>/connect/",
        AppConnectStartView.as_view(),
        name="app_connect_start",
    ),
    path(
        "api/v2/oauth/app/<str:provider_name>/start/",
        AppSignInStartView.as_view(),
        name="app_signin_start",
    ),
    path(
        "api/v2/oauth/<str:provider_name>/initiate/",
        OAuthInitiateView.as_view(),
        name="oauth_initiate",
    ),
    path(
        "api/v2/oauth/<str:provider_name>/callback/",
        OAuthCallbackView.as_view(),
        name="oauth_callback",
    ),
    path(
        "api/v2/integrations/me/",
        IntegrationsListView.as_view(),
        name="integrations_list",
    ),
    # Must precede the `<str:provider_name>` route below. It has an
    # extra path segment so the two can't actually collide today, but
    # keeping the more specific pattern first means a future change to
    # either one can't silently shadow this.
    path(
        "api/v2/integrations/account/<uuid:account_id>/",
        IntegrationsDisconnectAccountView.as_view(),
        name="integrations_disconnect_account",
    ),
    path(
        "api/v2/integrations/<str:provider_name>/",
        IntegrationsDisconnectView.as_view(),
        name="integrations_disconnect",
    ),
    # Google Calendar
    path("api/v2/calendar/list/", CalendarListView.as_view(), name="calendar_list"),
    # Before the `<str:event_id>` detail route — "aggregate" would
    # otherwise be captured as an event id.
    path(
        "api/v2/calendar/events/aggregate/",
        CalendarEventsAggregateView.as_view(),
        name="calendar_events_aggregate",
    ),
    path(
        "api/v2/calendar/events/",
        CalendarEventsView.as_view(),
        name="calendar_events",
    ),
    path(
        "api/v2/calendar/events/<str:event_id>/",
        CalendarEventDetailView.as_view(),
        name="calendar_event_detail",
    ),
    # GitHub PRs (read-only)
    path("api/v2/github/pulls/", GithubMyPullsView.as_view(), name="github_pulls"),
    path(
        "api/v2/github/accessible-repos/",
        GithubAccessibleReposView.as_view(),
        name="github_accessible_repos",
    ),
    path(
        "api/v2/github/pulls/<str:owner>/<str:repo>/<str:number>/",
        GithubPullDetailView.as_view(),
        name="github_pull_detail",
    ),
    # The GitHub App's webhook — links PRs and closes tasks on merge.
    path(
        "api/v2/github/app/webhook/",
        GithubAppWebhookView.as_view(),
        name="github_app_webhook",
    ),
    # Billing — Stripe self-serve subscriptions (tier system).
    path("api/v2/billing/config/", BillingConfigView.as_view(), name="billing_config"),
    path("api/v2/billing/plans/", BillingPlansView.as_view(), name="billing_plans"),
    path("api/v2/billing/checkout/", BillingCheckoutView.as_view(), name="billing_checkout"),
    path(
        "api/v2/billing/credit-packs/",
        BillingCreditPacksView.as_view(),
        name="billing_credit_packs",
    ),
    path(
        "api/v2/billing/credit-packs/checkout/",
        BillingCreditPackCheckoutView.as_view(),
        name="billing_credit_pack_checkout",
    ),
    path("api/v2/billing/portal/", BillingPortalView.as_view(), name="billing_portal"),
    path("api/v2/billing/refresh/", BillingRefreshView.as_view(), name="billing_refresh"),
    path(
        "api/v2/billing/subscription/",
        BillingSubscriptionView.as_view(),
        name="billing_subscription",
    ),
    path(
        "api/v2/billing/team/config/",
        TeamBillingConfigView.as_view(),
        name="team_billing_config",
    ),
    path(
        "api/v2/billing/team/checkout/",
        TeamBillingCheckoutView.as_view(),
        name="team_billing_checkout",
    ),
    path(
        "api/v2/billing/team/portal/",
        TeamBillingPortalView.as_view(),
        name="team_billing_portal",
    ),
    path(
        "api/v2/billing/stripe/webhook/",
        StripeWebhookView.as_view(),
        name="stripe_webhook",
    ),
    # Branches matching a task's display ID (e.g. branches containing "GEN-42").
    path(
        "api/v2/github/branches/for-task/",
        GithubBranchesForTaskView.as_view(),
        name="github_branches_for_task",
    ),
    # PRs whose head branches match a task's display ID — drives the
    # task table's PR column.
    path(
        "api/v2/github/pulls/for-task/",
        GithubPullsForTaskView.as_view(),
        name="github_pulls_for_task",
    ),
    # Batched variant: one request resolves the PR column for a whole
    # table paint (?task_ids=1,2,3) instead of one request per row.
    path(
        "api/v2/github/pulls/for-tasks/",
        GithubPullsForTasksView.as_view(),
        name="github_pulls_for_tasks",
    ),
    path("api/v2/user/profile/", UserProfileView.as_view(), name="update_status"),
    path("api/v2/user/me/", UserInfoView.as_view(), name="user_me"),
    path(
        "api/v2/user/profile/image/",
        UserProfileImageView.as_view(),
        name="update_user_profile_image",
    ),
    path(
        "api/v2/user/notification-preferences/",
        NotificationPreferenceView.as_view(),
        name="user_notification_preferences",
    ),
    # Apple push for the phone app (MIP-3487): for an app session only.
    path("api/v2/app/push/", AppPushView.as_view(), name="app_push"),
    path("api/v2/app/push/reply/", AppPushReplyView.as_view(), name="app_push_reply"),
    path("api/v2/app/push/ring/", AppPushRingView.as_view(), name="app_push_ring"),
    path(
        "api/v2/user/push-subscriptions/",
        PushSubscriptionView.as_view(),
        name="user_push_subscriptions",
    ),
    path(
        "api/v2/user/presence/heartbeat/",
        PresenceHeartbeatView.as_view(),
        name="user_presence_heartbeat",
    ),
    path(
        "api/v2/user/presence/app/",
        PresenceAppView.as_view(),
        name="user_presence_app",
    ),
    path(
        "api/v2/user/app-link/",
        AppLinkView.as_view(),
        name="user_app_link",
    ),
    path(
        "api/v2/user/presence/teams/",
        PresenceAudienceView.as_view(),
        name="user_presence_teams",
    ),
    # Runtime config — per-chat-type rollout flags + panic switch.
    # Polled by the client every 60s. Source of truth for whether a
    # given user falls into the v3-chat canary bucket.
    path(
        "api/v2/runtime-config/",
        RuntimeConfigView.as_view(),
        name="runtime_config",
    ),
    # The small reads of a page load in one request (MIP-2720): each part runs
    # that endpoint's own view, so its checks are the endpoint's.
    path("api/v2/bootstrap/", BootstrapView.as_view(), name="bootstrap"),
    # Interaction timings the browser measured (MIP-957): logged as
    # `perf.client` lines, never stored.
    path("api/v2/client-perf/", ClientPerfView.as_view(), name="client_perf"),
    # "What changed?" (MIP-970): one token per collection the web client keeps a
    # copy of, so it refetches only what moved.
    path("api/v2/changes/", ChangesView.as_view(), name="changes"),
    path(
        "api/v2/user/preferences/auto-close-on-pr-merge/",
        AutoCloseOnPrMergePreferenceView.as_view(),
        name="auto_close_on_pr_merge_preference",
    ),
    path(
        "api/v2/user/preferences/auto-sync-tasks-to-calendar/",
        AutoSyncTasksToCalendarPreferenceView.as_view(),
        name="auto_sync_tasks_to_calendar_preference",
    ),
    path(
        "api/v2/user/preferences/spotlight-web-search/",
        SpotlightWebSearchPreferenceView.as_view(),
        name="spotlight_web_search_preference",
    ),
    path(
        "api/v2/user/preferences/ui-settings/",
        UiSettingsPreferenceView.as_view(),
        name="ui_settings_preference",
    ),
    # Break-glass team-ownership recovery. See
    # `origin/services/ownership_claim.py` for the policy.
    path(
        "api/v2/team/ownership-claim/request/",
        TeamOwnershipClaimRequestView.as_view(),
        name="team_ownership_claim_request",
    ),
    path(
        "api/v2/team/ownership-claim/",
        TeamOwnershipClaimStatusView.as_view(),
        name="team_ownership_claim_status",
    ),
    path(
        "api/v2/team/ownership-claim/respond/",
        TeamOwnershipClaimRespondView.as_view(),
        name="team_ownership_claim_respond",
    ),
    path(
        "api/v2/team/ownership-claim/finalize/",
        TeamOwnershipClaimFinalizeView.as_view(),
        name="team_ownership_claim_finalize",
    ),
    path(
        "api/v2/user/preferences/timezone/",
        TimezonePreferenceView.as_view(),
        name="timezone_preference",
    ),
    path(
        "api/v2/user/account/export/",
        AccountExportView.as_view(),
        name="account_export",
    ),
    path(
        "api/v2/user/confirm-password/",
        ConfirmPasswordView.as_view(),
        name="confirm_password",
    ),
    path(
        "api/v2/user/account/",
        AccountDeletionView.as_view(),
        name="account_deletion",
    ),
    path(
        "api/v2/user/preferences/language/",
        LanguagePreferenceView.as_view(),
        name="language_preference",
    ),
    # Anonymous unsubscribe (signed token in the path; GET confirms,
    # POST applies — see email_unsubscribe_views for why GET must never
    # mutate).
    path(
        "api/v2/email/unsubscribe/<str:token>/",
        email_unsubscribe,
        name="email_unsubscribe",
    ),
    # The ONE Anymail webhook Genos uses: Resend tracking → bounce/complaint
    # suppression, verified with the Svix signing secret
    # (ANYMAIL_RESEND_SIGNING_SECRET). Never `include("anymail.urls")`: that
    # mounts ~40 inbound/tracking routes for every other ESP, which check
    # HTTP basic auth against a WEBHOOK_SECRET Genos never sets, so anyone
    # could forge a bounce or complaint for any address (MIP-2298).
    path(
        "api/v2/email/anymail/resend/tracking/",
        ResendTrackingWebhookView.as_view(),
        name="resend_tracking_webhook",
    ),
    path(
        "api/v2/user/preferences/llm-model/",
        LlmModelPreferenceView.as_view(),
        name="llm_model_preference",
    ),
    path(
        "api/v2/user/preferences/content-length/",
        ContentLengthPreferenceView.as_view(),
        name="content_length_preference",
    ),
    path(
        "api/v2/user/preferences/share-answers/",
        ShareAnswersPreferenceView.as_view(),
        name="share_answers_preference",
    ),
    path(
        "api/v2/user/preferences/member-events/",
        MemberEventsPreferenceView.as_view(),
        name="member_events_preference",
    ),
    # The "today" briefing for the Tasks dashboard and the Genos page (MIP-1005, MIP-1696).
    path("api/v2/briefing/today/", BriefingTodayView.as_view(), name="briefing_today"),
    path(
        "api/v2/briefing/today/next/",
        BriefingTodayNextView.as_view(),
        name="briefing_today_next",
    ),
    # What Genos remembers: see, correct, delete (MIP-1088). The delete route is last so the
    # fixed words above it are never read as a `what`.
    path("api/v2/user/memory/", MemoryOverviewView.as_view(), name="memory_overview"),
    path("api/v2/user/memory/top/", MemoryTopView.as_view(), name="memory_top"),
    path(
        "api/v2/user/memory/marks/<int:task_id>/",
        MemoryMarkView.as_view(),
        name="memory_mark",
    ),
    path("api/v2/user/memory/tuning/", MemoryTuningView.as_view(), name="memory_tuning"),
    path("api/v2/user/memory/<slug:what>/", MemoryForgetView.as_view(), name="memory_forget"),
    path(
        "api/v2/user/calendar-sync/backfill/",
        CalendarSyncBackfillView.as_view(),
        name="calendar_sync_backfill",
    ),
    # Team
    # Public-API credentials (readiness plan §4.4). JWT-only by design:
    # a leaked key must not be able to mint more keys or revoke the ones
    # that would let you notice.
    path("api/v2/webhooks/", WebhookListCreateView.as_view(), name="webhooks"),
    path(
        "api/v2/webhooks/<uuid:webhook_id>/",
        WebhookDetailView.as_view(),
        name="webhook_detail",
    ),
    path("api/v2/api-keys/", ApiKeyListCreateView.as_view(), name="api_keys"),
    path("api/v2/api-keys/<uuid:key_id>/", ApiKeyDetailView.as_view(), name="api_key_detail"),
    path(
        "api/v2/api-keys/<uuid:key_id>/resume/",
        ApiKeyResumeView.as_view(),
        name="api_key_resume",
    ),
    path(
        "api/v2/mcp/connections/<uuid:connection_id>/resume/",
        McpConnectionResumeView.as_view(),
        name="mcp_connection_resume",
    ),
    # Connecting an AI app over MCP (MIP-1077): the consent page's two calls.
    path(
        "api/v2/mcp/oauth/consent/context/",
        McpConsentContextView.as_view(),
        name="mcp_oauth_consent_context",
    ),
    path("api/v2/schedules/", ScheduleListView.as_view(), name="schedules"),
    path(
        "api/v2/schedules/dashboards/",
        ScheduleDashboardsView.as_view(),
        name="schedule_dashboards",
    ),
    path(
        "api/v2/schedules/<uuid:schedule_id>/",
        ScheduleDetailView.as_view(),
        name="schedule_detail",
    ),
    path(
        "api/v2/schedules/<uuid:schedule_id>/run/",
        ScheduleRunView.as_view(),
        name="schedule_run",
    ),
    path("api/v2/skills/", SkillListView.as_view(), name="skills"),
    path("api/v2/skills/import/", SkillImportView.as_view(), name="skill_import"),
    path("api/v2/skills/name-check/", SkillNameCheckView.as_view(), name="skill_name_check"),
    path("api/v2/skills/hub/", SkillHubView.as_view(), name="skill_hub"),
    path("api/v2/skills/hub/tags/", SkillHubTagsView.as_view(), name="skill_hub_tags"),
    path("api/v2/skills/tags/", SkillTagListView.as_view(), name="skill_tags"),
    path("api/v2/skills/tags/<int:tag_id>/", SkillTagDetailView.as_view(), name="skill_tag_detail"),
    path("api/v2/skills/profile/", SkillProfileView.as_view(), name="skill_profile"),
    path(
        "api/v2/skills/effort-levels/",
        SkillEffortLevelsView.as_view(),
        name="skill_effort_levels",
    ),
    path("api/v2/skills/<uuid:skill_id>/", SkillDetailView.as_view(), name="skill_detail"),
    path(
        "api/v2/skills/<uuid:skill_id>/versions/",
        SkillVersionListView.as_view(),
        name="skill_versions",
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/versions/<int:version_no>/",
        SkillVersionDetailView.as_view(),
        name="skill_version_detail",
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/publish/", SkillPublishView.as_view(), name="skill_publish"
    ),
    path("api/v2/skills/<uuid:skill_id>/copy/", SkillCopyView.as_view(), name="skill_copy"),
    path(
        "api/v2/skills/<uuid:skill_id>/install/", SkillInstallView.as_view(), name="skill_install"
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/update-diff/",
        SkillUpdateDiffView.as_view(),
        name="skill_update_diff",
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/run-card/", SkillRunCardView.as_view(), name="skill_run_card"
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/confirm/", SkillConfirmView.as_view(), name="skill_confirm"
    ),
    path("api/v2/skills/<uuid:skill_id>/star/", SkillStarView.as_view(), name="skill_star"),
    path("api/v2/skills/<uuid:skill_id>/export/", SkillExportView.as_view(), name="skill_export"),
    path("api/v2/skills/<uuid:skill_id>/report/", SkillReportView.as_view(), name="skill_report"),
    path(
        "api/v2/skills/<uuid:skill_id>/takedown/",
        SkillTakedownView.as_view(),
        name="skill_takedown",
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/editors/",
        SkillEditorsView.as_view(),
        name="skill_editors",
    ),
    path(
        "api/v2/skills/<uuid:skill_id>/editors/<uuid:user_id>/",
        SkillEditorDetailView.as_view(),
        name="skill_editor_detail",
    ),
    path("api/v2/skills/<uuid:skill_id>/hide/", SkillHideView.as_view(), name="skill_hide"),
    path(
        "api/v2/skills/<uuid:skill_id>/publish-check/",
        SkillPublishCheckView.as_view(),
        name="skill_publish_check",
    ),
    path("api/v2/agent/work/", AgentWorkView.as_view(), name="agent_work"),
    path("api/v2/agent/board/", AgentBoardView.as_view(), name="agent_board"),
    path("api/v2/agent/first-steps/", FirstStepsView.as_view(), name="agent_first_steps"),
    path(
        "api/v2/agent/track-record/",
        AgentTrackRecordView.as_view(),
        name="agent_track_record",
    ),
    path("api/v2/mcp/connections/", McpConnectionListView.as_view(), name="mcp_connections"),
    path(
        "api/v2/mcp/connections/quiet/",
        McpConnectionQuietView.as_view(),
        name="mcp_connections_quiet",
    ),
    path(
        "api/v2/mcp/connections/<uuid:connection_id>/",
        McpConnectionDetailView.as_view(),
        name="mcp_connection_detail",
    ),
    path(
        "api/v2/mcp/oauth/consent/decision/",
        McpConsentDecisionView.as_view(),
        name="mcp_oauth_consent_decision",
    ),
    path("api/v2/team/api-keys/", TeamApiKeyListView.as_view(), name="team_api_keys"),
    path(
        "api/v2/team/mcp-connections/",
        TeamMcpConnectionListView.as_view(),
        name="team_mcp_connections",
    ),
    path(
        "api/v2/team/mcp-connections/<uuid:connection_id>/",
        TeamMcpConnectionDetailView.as_view(),
        name="team_mcp_connection_detail",
    ),
    path(
        "api/v2/team/api-keys/<uuid:key_id>/",
        TeamApiKeyDetailView.as_view(),
        name="team_api_key_detail",
    ),
    path(
        "api/v2/team/security-events/",
        TeamSecurityEventListView.as_view(),
        name="team_security_events",
    ),
    path(
        "api/v2/team/agent-use/",
        TeamAgentUseView.as_view(),
        name="team_agent_use",
    ),
    path(
        "api/v2/team/storage/",
        TeamStorageUsageView.as_view(),
        name="team_storage_usage",
    ),
    path(
        "api/v2/user/security-events/",
        MySecurityEventListView.as_view(),
        name="my_security_events",
    ),
    path("api/v2/team/create/", TeamMasterView.as_view(), name="join_team"),
    # A new person's own first workspace, made without a form (MIP-3427).
    path("api/v2/team/start/", TeamStartView.as_view(), name="team_start"),
    # The app only PUTs here (rename / transfer). POST is `team/create/`'s,
    # and answered here as well it was a second, unlooked-at create route.
    path(
        "api/v2/team/profile/",
        TeamMasterView.as_view(http_method_names=["put", "options"]),
        name="team_profile",
    ),
    path("api/v2/team/exist/", CheckTeamExistsView.as_view(), name="exist_team"),
    path("api/v2/team/join/", TeamMembersView.as_view(), name="exist_team"),
    path("api/v2/team/join/requests/", TeamJoinRequestsView.as_view(), name="team_join_requests"),
    path("api/v2/team/leave/", LeaveTeamView.as_view(), name="leave_team"),
    path(
        "api/v2/team/join/fromInbox/",
        JoinTeamFromInboxView.as_view(),
        name="join_team_from_inbox",
    ),
    # Invite by email (owner-only send; public preview; authed accept).
    path("api/v2/team/invite/", InviteTeamMembersView.as_view(), name="team_invite"),
    path("api/v2/team/invites/", TeamInviteListView.as_view(), name="team_invites"),
    path("api/v2/team/invite/revoke/", TeamInviteRevokeView.as_view(), name="team_invite_revoke"),
    path(
        "api/v2/team/invite/preview/",
        InvitePreviewView.as_view(),
        name="team_invite_preview",
    ),
    path(
        "api/v2/team/invite/accept/",
        InviteAcceptView.as_view(),
        name="team_invite_accept",
    ),
    path(
        "api/v2/team/profile/image/",
        TeamProfileImageView.as_view(),
        name="update_team_profile_image",
    ),
    path("api/v2/team/getMyTeams/", GetMyTeamsView.as_view(), name="get_my_team"),
    path("api/v2/team/getTeamMembers/", GetTeamMembersView.as_view(), name="get_team_members"),
    # Permission role (editor/viewer) of one member. Not the user's
    # `role` job title — see services/member_roles.py.
    path(
        "api/v2/team/member-role/",
        TeamMemberRoleView.as_view(),
        name="team_member_role",
    ),
    # The sample data made with the team, previewed (GET) and removed (POST): owner only.
    path("api/v2/team/sample-data/", SampleDataView.as_view(), name="team_sample_data"),
    # Slack export import (MIP-1836): owner only; preview, commit, runs, undo.
    path(
        "api/v2/team/import/slack/preview/",
        SlackImportPreviewView.as_view(http_method_names=["post", "options"]),
        name="slack_import_preview",
    ),
    path(
        "api/v2/team/import/slack/",
        SlackImportView.as_view(http_method_names=["post", "options"]),
        name="slack_import",
    ),
    path(
        "api/v2/team/import/slack/runs/",
        SlackImportRunsView.as_view(http_method_names=["get", "options"]),
        name="slack_import_runs",
    ),
    path(
        "api/v2/team/import/slack/runs/<uuid:run_id>/undo/",
        SlackImportUndoView.as_view(http_method_names=["get", "post", "options"]),
        name="slack_import_undo",
    ),
    path(
        "api/v2/team/member/remove/",
        RemoveTeamMemberView.as_view(),
        name="team_member_remove",
    ),
    path(
        "api/v2/team/getTeamMemberInfo/",
        GetTeamMemberInfoView.as_view(),
        name="get_team_member_info",
    ),
    # Cross-team sharing. Two one-time approvals (connect, then share)
    # and one repeatable roster the guest team runs itself — see
    # views/common/team_connection_views.py.
    path(
        "api/v2/team/connection/",
        TeamConnectionView.as_view(),
        name="team_connection",
    ),
    path(
        "api/v2/team/connection/respond/",
        TeamConnectionRespondView.as_view(),
        name="team_connection_respond",
    ),
    path(
        "api/v2/team/connection/revoke/",
        TeamConnectionRevokeView.as_view(),
        name="team_connection_revoke",
    ),
    path("api/v2/team/share/", ExternalShareView.as_view(), name="external_share"),
    path(
        "api/v2/team/share/respond/",
        ExternalShareRespondView.as_view(),
        name="external_share_respond",
    ),
    path(
        "api/v2/team/share/revoke/",
        ExternalShareRevokeView.as_view(),
        name="external_share_revoke",
    ),
    path(
        "api/v2/team/share/object/",
        ExternalShareObjectView.as_view(),
        name="external_share_object",
    ),
    path(
        "api/v2/team/share/participants/",
        ExternalShareParticipantsView.as_view(),
        name="external_share_participants",
    ),
    # Read-back for the live relay of a cross-team request. The sockets
    # service calls this with the requester's token so the addressee's
    # open inbox gets the card without a reload.
    path(
        "api/v2/team/notice/",
        CrossTeamNoticeView.as_view(),
        name="cross_team_notice",
    ),
    # Mention groups (Slack-style @group). team-scoped CRUD + bulk
    # group→user resolver used by the Flask mention pipeline.
    path("api/v2/mention-group/", MentionGroupView.as_view(), name="mention_group"),
    path(
        "api/v2/mention-group/members/",
        MentionGroupMembersView.as_view(),
        name="mention_group_members",
    ),
    path(
        "api/v2/mention-group/links/",
        MentionGroupLinkView.as_view(),
        name="mention_group_links",
    ),
    path(
        "api/v2/mention-group/links/reconfirm/",
        MentionGroupLinkReconfirmView.as_view(),
        name="mention_group_link_reconfirm",
    ),
    path(
        "api/v2/mention-group/preview/",
        MentionGroupPreviewView.as_view(),
        name="mention_group_preview",
    ),
    path(
        "api/v2/mention-group/roles/",
        MentionGroupRolesView.as_view(),
        name="mention_group_roles",
    ),
    path(
        "api/v2/mention-group/resolve/",
        MentionGroupResolveView.as_view(),
        name="mention_group_resolve",
    ),
    # GIF search proxy (GIPHY key stays server-side).
    path("api/v2/gif/search/", GifSearchView.as_view(), name="gif_search"),
    # Team custom emoji (Slack-style :name: images, incl. animated GIFs).
    path("api/v2/team-emoji/", TeamEmojiView.as_view(), name="team_emoji"),
    path(
        "api/v2/team-emoji/default-pictures/",
        DefaultEmojiPicturesView.as_view(),
        name="default_emoji_pictures",
    ),
    # Inbox
    path("api/v2/inbox/", InboxItemView.as_view(), name="inbox_item"),
    # Mark every Activity up to an item read in one call (MIP-1627).
    path("api/v2/inbox/mark-read/", InboxMarkReadView.as_view(), name="inbox_mark_read"),
    # What an AI-made item cost is on the item; these turn its source off and back on (MIP-1209).
    path("api/v2/inbox/<int:item_id>/ai/", InboxAiSourceView.as_view(), name="inbox_ai_source"),
    path("api/v2/inbox/<int:item_id>/ai/off/", InboxAiOffView.as_view(), name="inbox_ai_off"),
    path("api/v2/inbox/<int:item_id>/ai/on/", InboxAiOnView.as_view(), name="inbox_ai_on"),
    path(
        "api/v2/inbox/joinTeamRequest/",
        InboxItemForJoinTeamRequestView.as_view(),
        name="inbox_join_team_request_item",
    ),
    path(
        "api/v2/inbox/joinProjectRequest/",
        InboxItemForJoinProjectRequestView.as_view(),
        name="inbox_join_project_request_item",
    ),
    path(
        "api/v2/inbox/joinGMRequest/",
        InboxItemForJoinGMRequestView.as_view(),
        name="inbox_join_gm_request_item",
    ),
    path(
        "api/v2/gm/join/fromInbox/",
        JoinGMFromInboxView.as_view(),
        name="join_gm_from_inbox",
    ),
    path(
        "api/v2/inbox/noteAccessRequest/",
        InboxItemForNoteAccessRequestView.as_view(),
        name="inbox_note_access_request_item",
    ),
    path(
        "api/v2/note/role/fromInbox/",
        GrantNoteAccessFromInboxView.as_view(),
        name="grant_note_access_from_inbox",
    ),
    # Report, block and allowed words (MIP-3627); 404 while REPORT_AND_BLOCK_ENABLED is off.
    path("api/v3/reports/", ReportsView.as_view(), name="reports"),
    path("api/v3/reports/<uuid:report_id>/", ReportView.as_view(), name="report"),
    path(
        "api/v3/reports/<uuid:report_id>/answer/", ReportAnswerView.as_view(), name="report_answer"
    ),
    path(
        "api/v3/reports/<uuid:report_id>/delete-item/",
        ReportDeleteItemView.as_view(),
        name="report_delete_item",
    ),
    path("api/v3/blocks/", BlocksView.as_view(), name="blocks"),
    path("api/v3/blocks/<uuid:user_id>/", BlockView.as_view(), name="block"),
    path(
        "api/v3/teams/<uuid:team_id>/allowed-words/",
        AllowedWordsView.as_view(),
        name="allowed_words",
    ),
    path(
        "api/v3/teams/<uuid:team_id>/allowed-words/<int:word_id>/",
        AllowedWordView.as_view(),
        name="allowed_word",
    ),
    path("api/v3/text-check/", TextCheckView.as_view(), name="text_check"),
    path("api/v2/getPageTitle/", PageTitleView.as_view(), name="get_page_title"),
]
