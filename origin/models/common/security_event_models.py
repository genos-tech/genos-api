"""Append-only security audit log (MIP-725).

One row per security-relevant action: sign-ins (both outcomes), API-key
create / revoke / use / failed use, role and membership changes, invites,
exports, account deletion, webhook and OAuth connections, and the
anomaly alerts raised over them. Written by
`origin.services.security_events.record_security_event`, never directly.

**Append-only.** A row can't be updated, and only the retention prune
may delete one (`SecurityEvent.objects.prune`). Instance `save()` on an
existing row, instance `delete()`, and queryset `update()` / `delete()`
all raise. That doesn't stop raw SQL or a superuser in a shell, but it
does stop every ORM path a view or service could reach by accident,
which is the failure that would make the trail lie.

**Self-contained rows.** The actor, team and target are stored as plain
ids plus a label captured at write time, not as foreign keys. A trail
that cascades or nulls out when an account or team is deleted is useless
at exactly the moment a breach notification needs it, and account
deletion anonymises the email we would otherwise be joining to.
"""

from __future__ import annotations

from django.db import models
from django.utils import timezone


class SecurityAction(models.TextChoices):
    SIGNIN_SUCCEEDED = "signin.succeeded", "Signed in"
    SIGNIN_FAILED = "signin.failed", "Sign-in failed"
    SIGNOUT = "signout", "Signed out"
    # A rotated refresh token came back after its grace window: the whole login family is revoked
    # (MIP-2242). Count of tokens only.
    REFRESH_REUSED = "session.refresh_reused", "Session ended: sign-in token reused"
    # The phone app (MIP-3539): it was given two tokens for one, and only one of them can go on.
    # The first ends the session, the second is only noted (once per renewal).
    RENEWALS_CROSSED = "session.renewals_crossed", "Phone signed out: session renewed twice at once"
    DROPPED_TOKEN_USED = "session.dropped_token_used", "Phone: outdated session token used"
    # From the list of signed-in phones in Settings (MIP-3538). One row for one press; the count
    # says how many phones.
    PHONE_SIGNED_OUT = "session.phone_signed_out", "Phone signed out from Settings"
    PASSWORD_RESET_REQUESTED = "password.reset_requested", "Password reset requested"
    PASSWORD_RESET = "password.reset", "Password reset"
    MCP_CONNECTED = "mcp.connected", "AI app connected"
    MCP_UPDATED = "mcp.updated", "AI app access changed"
    # Once per connection, address and hour, not per call (like `api_key.used`).
    MCP_USED = "mcp.used", "AI app used"
    MCP_REJECTED = "mcp.rejected", "AI app refused"
    # One per destructive tool call, so a delete leaves a trace of who made it after the row
    # is gone (MIP-1140). Names and ids only: see `security_events.note_mcp_destructive`.
    MCP_DESTRUCTIVE = "mcp.destructive", "AI app destructive call"
    MCP_DISCONNECTED = "mcp.disconnected", "AI app disconnected"
    API_KEY_CREATED = "api_key.created", "API key created"
    API_KEY_REVOKED = "api_key.revoked", "API key revoked"
    # Once per key, address and hour, not per request.
    API_KEY_USED = "api_key.used", "API key used"
    API_KEY_REJECTED = "api_key.rejected", "API key rejected"
    MEMBER_ADDED = "member.added", "Member added"
    MEMBER_REMOVED = "member.removed", "Member removed or left"
    # A group chat deleted, softly or for good (MIP-1716): a hard delete leaves nothing else to
    # say who erased a company's chat. Names and counts only, never message text.
    CHANNEL_DELETED = "channel.deleted", "Group chat deleted"
    # A person's own data deleted for good, ahead of the 30-day window (MIP-1584). Ids and counts
    # only: never a title, a word of text or a file name.
    DATA_FORCE_DELETED = "data.force_deleted", "Data deleted permanently"
    # Archive and restore of a project or group chat (MIP-1693). Counts and ids only.
    PROJECT_ARCHIVED = "project.archived", "Project archived"
    PROJECT_RESTORED = "project.restored", "Project restored"
    CHANNEL_ARCHIVED = "channel.archived", "Group chat archived"
    CHANNEL_RESTORED = "channel.restored", "Group chat restored"
    # The sample data a team was made with, removed in one action (MIP-1706). Counts only.
    SAMPLE_DATA_REMOVED = "sample_data.removed", "Sample data removed"
    ROLE_CHANGED = "role.changed", "Role changed"
    OWNER_TRANSFERRED = "owner.transferred", "Ownership transferred"
    INVITE_SENT = "invite.sent", "Invite sent"
    INVITE_REVOKED = "invite.revoked", "Invite revoked"
    INVITE_ACCEPTED = "invite.accepted", "Invite accepted"
    EXPORT = "data.exported", "Data exported"
    ACCOUNT_DELETED = "account.deleted", "Account deleted"
    WEBHOOK_CREATED = "webhook.created", "Webhook created"
    WEBHOOK_DELETED = "webhook.deleted", "Webhook deleted"
    WEBHOOK_PAUSED = "webhook.paused", "Webhook paused"
    OAUTH_CONNECTED = "oauth.connected", "Account connected"
    OAUTH_DISCONNECTED = "oauth.disconnected", "Account disconnected"
    ALERT_EXPORT = "alert.export", "Alert: data exported"
    ALERT_FORBIDDEN_BURST = "alert.forbidden_burst", "Alert: many refused requests"
    # A wrong password typed into the "confirm your password" step before a key, webhook or AI-app
    # connection (MIP-2290). Written per failure, count only; never the password.
    RECENT_AUTH_FAILED = "recent_auth.failed", "Password confirmation failed"
    ALERT_RECENT_AUTH_GUESSING = (
        "alert.recent_auth_guessing",
        "Alert: repeated wrong password confirmations",
    )
    ALERT_SIGNIN_SPRAY = "alert.signin_spray", "Alert: failed sign-ins across many accounts"
    ALERT_WRITE_VOLUME = "alert.write_volume", "Alert: one key or app rewrote many items"
    ALERT_READ_VOLUME = "alert.read_volume", "Alert: unusual read volume"
    # A key or connected app paused by the detector, and re-enabled by its owner (MIP-2259).
    CREDENTIAL_SUSPENDED = "credential.suspended", "Key or app suspended"
    CREDENTIAL_RESUMED = "credential.resumed", "Key or app re-enabled"
    # Taken from a shell by an operator, `manage.py operator_cutoff`
    # (MIP-865). The reason and the operator's OS user are in the metadata.
    OPERATOR_USER_DEACTIVATED = "operator.user_deactivated", "Operator: user cut off"
    OPERATOR_API_KEY_REVOKED = "operator.api_key_revoked", "Operator: API key revoked"
    OPERATOR_TEAM_KEYS_REVOKED = "operator.team_keys_revoked", "Operator: team API keys revoked"
    # Connected AI apps (MIP-2638). Ids and counts only.
    OPERATOR_MCP_CONNECTION_REVOKED = (
        "operator.mcp_connection_revoked",
        "Operator: AI app disconnected",
    )
    OPERATOR_TEAM_CONNECTIONS_REVOKED = (
        "operator.team_connections_revoked",
        "Operator: team AI apps disconnected",
    )
    # An operator looked at what a key or app did (`--show`, and the activity report). The row has
    # no team, so it is in no member's or owner's security log view.
    OPERATOR_ACCESS_VIEWED = "operator.access_viewed", "Operator: key or app activity read"
    # Two-factor sign-in (MIP-2239). Method and counts only, never a code or a secret.
    MFA_ENABLED = "mfa.enabled", "Two-factor sign-in turned on"
    MFA_DISABLED = "mfa.disabled", "Two-factor sign-in turned off"
    MFA_FAILED = "mfa.failed", "Second factor refused"
    MFA_RECOVERY_USED = "mfa.recovery_used", "Recovery code used"
    MFA_RECOVERY_REGENERATED = "mfa.recovery_regenerated", "Recovery codes replaced"
    OPERATOR_MFA_RESET = "operator.mfa_reset", "Operator: two-factor reset"
    # Passkeys (MIP-2980). The row id only, never the credential id, the key or the label text.
    PASSKEY_ADDED = "passkey.added", "Passkey added"
    PASSKEY_REMOVED = "passkey.removed", "Passkey removed"
    PASSKEY_RENAMED = "passkey.renamed", "Passkey renamed"
    PASSKEY_SUSPENDED = "passkey.suspended", "Passkey paused"
    PASSKEY_RESUMED = "passkey.resumed", "Passkey re-enabled"
    PASSKEY_REAUTH = "passkey.reauth", "Confirmed with a passkey"
    OPERATOR_INTERNAL_MARK = "operator.internal_mark_changed", "Operator: internal mark changed"
    OPERATOR_TEAM_RESET = "operator.test_team_reset", "Operator: test team emptied"
    # Every management command run at a production shell (MIP-2260). Command name and redacted
    # arguments only; `shell` rows say a shell was open, never what ran in it.
    OPS_COMMAND = "ops.command", "Operator: command run"
    OPS_SHELL_OPENED = "ops.shell_opened", "Operator: shell opened"
    OPS_SHELL_CLOSED = "ops.shell_closed", "Operator: shell closed"
    # A report of content or a person (MIP-3627). The report's id only: who and what it is about is on
    # the report. Written with no team, so a team's log does not list it.
    REPORT_SENT = "report.sent", "Report sent"
    REPORT_ANSWERED = "report.answered", "Report answered"
    ALERT_OPS_COMMAND_UNLISTED = "alert.ops_command_unlisted", "Alert: unlisted operator command"


class SecuritySource(models.TextChoices):
    APP = "app", "App"
    API_KEY = "api_key", "API key"
    MCP = "mcp", "MCP"
    AGENT = "agent", "Agent"
    SYSTEM = "system", "System"
    # No authenticated caller: a sign-in attempt, a reset request.
    ANONYMOUS = "anonymous", "Anonymous"
    # A person at a shell with production access, not a request: the
    # incident-response commands (MIP-865).
    OPERATOR = "operator", "Operator"


class AppendOnlyError(RuntimeError):
    """A security event was about to be changed or deleted."""


class SecurityEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AppendOnlyError("Security events are append-only.")

    def delete(self):
        raise AppendOnlyError("Security events are append-only; use SecurityEvent.objects.prune().")

    def prune(self, before) -> int:
        """Delete every row older than `before`. The retention job's only
        way in, so the one path that removes rows is easy to find."""
        deleted, _ = models.QuerySet.delete(self.filter(ts_created_at__lt=before))
        return deleted


class SecurityEvent(models.Model):
    event_id = models.BigAutoField(primary_key=True)
    ts_created_at = models.DateTimeField(default=timezone.now, db_index=True)
    action = models.CharField(max_length=40, choices=SecurityAction.choices)
    # Who did it. Null when nobody was signed in (a failed sign-in for an
    # unknown address) — `actor_label` then holds what they typed.
    actor_id = models.UUIDField(null=True, blank=True)
    actor_label = models.CharField(max_length=254, blank=True, default="")
    # Which team it concerns. Null for actions that belong to a person,
    # not a team (sign-in, export, account deletion, OAuth connections):
    # those are visible to the person, not to a team owner.
    team_id = models.UUIDField(null=True, blank=True)
    target_type = models.CharField(max_length=32, blank=True, default="")
    target_id = models.CharField(max_length=64, blank=True, default="")
    target_label = models.CharField(max_length=254, blank=True, default="")
    source = models.CharField(max_length=16, choices=SecuritySource.choices)
    # The API key that made the request, when one did.
    api_key_id = models.UUIDField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)

    objects = SecurityEventQuerySet.as_manager()

    class Meta:
        ordering = ["-event_id"]
        indexes = [
            models.Index(fields=["team_id", "-event_id"], name="secevent_team_recent"),
            models.Index(fields=["actor_id", "-event_id"], name="secevent_actor_recent"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError("Security events are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError("Security events are append-only.")

    def __str__(self) -> str:
        return f"{self.ts_created_at:%Y-%m-%d %H:%M:%S} {self.action} {self.actor_label}"
