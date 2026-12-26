"""Housekeeping prunes for credentials, invites and ops rows (MIP-1787).

Each *set* below is rows that have outlived their purpose and that nothing live depends on.
`prune_housekeeping` (the command) counts them by default and changes them only with `--apply`.
A set deletes its rows, or, when it names columns to blank, clears those and keeps the row.

What is deliberately NOT here: OAuth clients (`prune_oauth_clients`), security events
(`prune_security_events`), schedule reports and AI app notices have their own prunes.

Every set only ever matches a row that is dead by its own state AND past a grace period, so a
clock that is a little off, or a prune that runs late, can never touch a live thing:

* an access token / grant that has not expired, a refresh token that is neither revoked nor
  past its lifetime;
* a connection or API key that is not revoked (an API key past its expiry counts as dead);
* a pending invite that has not expired, or one that expired recently;
* a push subscription that registered or re-registered recently;
* the id of a create request made in the last 30 days;
* an alert that is still open;
* a report nobody has answered (of content or a person) or decided (of a skill).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from apis.mcp_oauth_settings import REFRESH_TOKEN_SECONDS

log = logging.getLogger(__name__)

# Rows a delete batch removes at a time, and the pause between batches: a prune must never hold a
# long lock on a table the app is using.
BATCH_SIZE = 500
BATCH_SLEEP_SECONDS = 0.2

# An OAuth access token or authorization code is useless the moment it expires; 30 days after that
# is only a margin for clock skew and for a person to look at a support question.
OAUTH_EXPIRED_GRACE_DAYS = 30
# A refresh token is dead when it was revoked, or when it is older than its lifetime
# (`REFRESH_TOKEN_SECONDS`, the library does not store an expiry). Either way 30 days of margin.
OAUTH_REFRESH_GRACE_DAYS = 30
# A sign-in (JWT) refresh token row is unusable once expired; the same margin. Its blacklist row
# goes with it.
JWT_EXPIRED_GRACE_DAYS = 30
# A revoked MCP connection or API key (and an API key that expired without being revoked) keeps
# its owner's choices and key metadata; it can never work again. 90 days is long enough to answer
# "what was that key" after the fact.
CREDENTIAL_REVOKED_GRACE_DAYS = 90
# An accepted or revoked invite has done its job; it still holds the invitee's address.
INVITE_DONE_GRACE_DAYS = 90
# A pending invite past `expires_at` cannot be accepted. Kept 30 days so a person who clicked it
# late can be told it expired, then it goes.
INVITE_EXPIRED_PENDING_GRACE_DAYS = 30
# The app re-registers a browser's subscription on every load, which touches `ts_updated_at`;
# 90 days without that means the browser is gone (a gone endpoint is removed at once on 404/410).
PUSH_IDLE_DAYS = 90
# A resolved alert is history; its `detail` can hold an address. Open alerts are never touched.
OPS_ALERT_RESOLVED_GRACE_DAYS = 90


# The record of what a rule did (MIP-2498); the task's own history keeps the lines.
AUTOMATION_RUN_DAYS = 90
# After a report of content or a person was answered (MIP-3627), or a report of a skill was decided
# (MIP-3663): the copied item and the reporter's note, then the rest of the report.
REPORT_TEXT_DAYS = 90
REPORT_DAYS = 365


def _days(n: int) -> timedelta:
    return timedelta(days=n)


def _refresh_dead_q(now) -> Q:
    return Q(revoked__lt=now - _days(OAUTH_REFRESH_GRACE_DAYS)) | Q(
        created__lt=now - timedelta(seconds=REFRESH_TOKEN_SECONDS) - _days(OAUTH_REFRESH_GRACE_DAYS)
    )


def oauth_refresh_tokens(now) -> QuerySet:
    from oauth2_provider.models import get_refresh_token_model  # noqa: PLC0415

    return get_refresh_token_model().objects.filter(_refresh_dead_q(now))


def oauth_access_tokens(now) -> QuerySet:
    """Expired for the grace period AND not the access token of a refresh token still alive."""
    from oauth2_provider.models import get_access_token_model, get_refresh_token_model  # noqa: PLC0415

    live_refresh = (
        get_refresh_token_model()
        .objects.filter(access_token=OuterRef("pk"))
        .exclude(_refresh_dead_q(now))
    )
    return (
        get_access_token_model()
        .objects.filter(expires__lt=now - _days(OAUTH_EXPIRED_GRACE_DAYS))
        .exclude(Exists(live_refresh))
    )


def oauth_grants(now) -> QuerySet:
    from oauth2_provider.models import get_grant_model  # noqa: PLC0415

    return get_grant_model().objects.filter(expires__lt=now - _days(OAUTH_EXPIRED_GRACE_DAYS))


def jwt_outstanding_tokens(now) -> QuerySet:
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken  # noqa: PLC0415

    return OutstandingToken.objects.filter(expires_at__lt=now - _days(JWT_EXPIRED_GRACE_DAYS))


def mcp_connections(now) -> QuerySet:
    from origin.models.common.mcp_connection_models import McpConnection  # noqa: PLC0415

    return McpConnection.objects.filter(revoked_at__lt=now - _days(CREDENTIAL_REVOKED_GRACE_DAYS))


def api_keys(now) -> QuerySet:
    from origin.models.common.api_key_models import ApiKey  # noqa: PLC0415

    cutoff = now - _days(CREDENTIAL_REVOKED_GRACE_DAYS)
    return ApiKey.objects.filter(
        Q(revoked_at__lt=cutoff) | Q(revoked_at__isnull=True, expires_at__lt=cutoff)
    )


def team_invites(now) -> QuerySet:
    from origin.models.common.invite_models import TeamInvite  # noqa: PLC0415

    done_cutoff = now - _days(INVITE_DONE_GRACE_DAYS)
    return TeamInvite.objects.filter(
        Q(
            status__in=["accepted", "revoked"],
            ts_accepted_at__isnull=False,
            ts_accepted_at__lt=done_cutoff,
        )
        | Q(
            status__in=["accepted", "revoked"],
            ts_accepted_at__isnull=True,
            ts_updated_at__lt=done_cutoff,
        )
        | Q(status="pending", expires_at__lt=now - _days(INVITE_EXPIRED_PENDING_GRACE_DAYS))
    )


def push_subscriptions(now) -> QuerySet:
    from origin.models.common.notification_models import PushSubscription  # noqa: PLC0415

    return PushSubscription.objects.filter(ts_updated_at__lt=now - _days(PUSH_IDLE_DAYS))


def ops_alerts(now) -> QuerySet:
    from origin.models.common.ops_models import OpsAlert  # noqa: PLC0415

    return OpsAlert.objects.filter(
        resolved_at__isnull=False, resolved_at__lt=now - _days(OPS_ALERT_RESOLVED_GRACE_DAYS)
    )


def erasure_events(now) -> QuerySet:
    """The ids-only erasure log past backup retention plus a margin (MIP-2249)."""
    from origin.models.common.erasure_models import RETENTION_DAYS, ErasureEvent  # noqa: PLC0415

    return ErasureEvent.objects.filter(erased_at__lt=now - _days(RETENTION_DAYS))


def automation_runs(now) -> QuerySet:
    from origin.models.task.automation_models import (  # noqa: PLC0415
        AutomationRun,
        AutomationRunState,
    )

    return AutomationRun.objects.filter(ts_done_at__lt=now - _days(AUTOMATION_RUN_DAYS)).exclude(
        state=AutomationRunState.PENDING
    )


def app_signin_grants(now) -> QuerySet:
    """Browser sign-ins no app came back for (MIP-3495). They live minutes; the next sign-in also
    removes them, so this is for when there is none."""
    from origin.models.common.app_signin_models import AppSignInGrant  # noqa: PLC0415

    # No margin: an expired row opens nothing, and it may hold what a new account would have had.
    return AppSignInGrant.objects.filter(expires_at__lt=now)


def app_signin_used_tickets(now) -> QuerySet:
    """Used connect start links (MIP-3495). One is refused by its age after minutes; the next use
    of a link also removes old rows."""
    from origin.models.common.app_signin_models import AppSignInUsedTicket  # noqa: PLC0415

    return AppSignInUsedTicket.objects.filter(expires_at__lt=now - _days(1))


def create_correlations(now) -> QuerySet:
    """Ids of create requests past the time a client would send one again (MIP-3600)."""
    from origin.models.common.create_correlation_models import CreateCorrelation  # noqa: PLC0415
    from origin.services.create_correlation import KEEP  # noqa: PLC0415

    return CreateCorrelation.objects.filter(ts_created_at__lt=now - KEEP)


def app_sessions(now) -> QuerySet:
    """Phones that were not used for so long that their session ran out (MIP-3484)."""
    from origin.models.common.app_session_models import AppSession  # noqa: PLC0415

    return AppSession.objects.filter(expires_at__lt=now)


def known_browsers(now) -> QuerySet:
    """Browsers whose cookie has run out by now (MIP-3834)."""
    from origin.models.common.known_browser_models import KnownBrowser  # noqa: PLC0415
    from origin.services.signin_notice import KEEP_DAYS  # noqa: PLC0415

    return KnownBrowser.objects.filter(ts_last_seen_at__lt=now - _days(KEEP_DAYS))


def content_report_texts(now) -> QuerySet:
    from origin.models.common.content_report_models import ContentReportText  # noqa: PLC0415

    return ContentReportText.objects.filter(report__answered_at__lt=now - _days(REPORT_TEXT_DAYS))


def content_reports(now) -> QuerySet:
    from origin.models.common.content_report_models import ContentReport  # noqa: PLC0415

    return ContentReport.objects.filter(answered_at__lt=now - _days(REPORT_DAYS))


def _skill_reports_decided_before(cutoff) -> QuerySet:
    from origin.models.skills.skill_models import REPORT_OPEN, SkillReport  # noqa: PLC0415

    return SkillReport.objects.filter(resolved_at__lt=cutoff).exclude(status=REPORT_OPEN)


def skill_report_notes(now) -> QuerySet:
    """Decided skill reports that still hold the reporter's note."""
    return _skill_reports_decided_before(now - _days(REPORT_TEXT_DAYS)).exclude(text="")


def skill_reports(now) -> QuerySet:
    return _skill_reports_decided_before(now - _days(REPORT_DAYS))


@dataclass(frozen=True)
class PruneSet:
    name: str
    queryset: Callable[..., QuerySet]
    # Columns to clear instead of deleting the row. The set's queryset must stop matching a row
    # once it is cleared.
    blank: dict | None = None


# Order matters on apply: refresh tokens go before the access tokens they point at.
SETS: tuple[PruneSet, ...] = (
    PruneSet("oauth_refresh_tokens", oauth_refresh_tokens),
    PruneSet("oauth_access_tokens", oauth_access_tokens),
    PruneSet("oauth_grants", oauth_grants),
    PruneSet("jwt_outstanding", jwt_outstanding_tokens),
    PruneSet("mcp_connections", mcp_connections),
    PruneSet("api_keys", api_keys),
    PruneSet("team_invites", team_invites),
    PruneSet("push_subscriptions", push_subscriptions),
    PruneSet("known_browsers", known_browsers),
    PruneSet("ops_alerts", ops_alerts),
    PruneSet("erasure_events", erasure_events),
    PruneSet("automation_runs", automation_runs),
    PruneSet("app_signin_grants", app_signin_grants),
    PruneSet("app_signin_used_tickets", app_signin_used_tickets),
    PruneSet("app_sessions", app_sessions),
    PruneSet("create_correlations", create_correlations),
    PruneSet("content_report_texts", content_report_texts),
    PruneSet("content_reports", content_reports),
    PruneSet("skill_report_notes", skill_report_notes, blank={"text": ""}),
    PruneSet("skill_reports", skill_reports),
)
BY_NAME = {s.name: s for s in SETS}


def count(name: str, now=None) -> int:
    return BY_NAME[name].queryset(now or timezone.now()).count()


def delete_in_batches(name: str, now=None, sleep: float = BATCH_SLEEP_SECONDS) -> int:
    """Delete one set a batch at a time (or blank it, for a set with `blank`); returns the number
    of rows. Re-evaluates the match each batch, so a row that turned live meanwhile is left alone,
    and a second run finds nothing."""
    now = now or timezone.now()
    blank = BY_NAME[name].blank
    qs = BY_NAME[name].queryset(now)
    model = qs.model
    total = 0
    while True:
        pks = list(qs.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])
        if not pks:
            return total
        batch = model.objects.filter(pk__in=pks).filter(pk__in=qs.values("pk"))
        if blank is None:
            batch.delete()
        else:
            batch.update(**blank)
        total += len(pks)
        if len(pks) < BATCH_SIZE:
            return total
        time.sleep(sleep)
