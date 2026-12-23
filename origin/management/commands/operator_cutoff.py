"""`python manage.py operator_cutoff` — cut a user, API keys or AI apps off, with an audit row
(MIP-865, MIP-2638).

The first hour of a breach is spent at a shell, and until this existed
the actions taken there (`update(is_active=False)`, `ApiKey.revoke()`)
left no `SecurityEvent`: the trail covered everything except what the
operator did about the incident. Each subcommand here acts AND records,
with `SecuritySource.OPERATOR`, the operator's OS user, and the reason.

Usage:
    python manage.py operator_cutoff user <user_id> --reason "<why>" [--dry-run]
    python manage.py operator_cutoff api-key <key_id_or_prefix> --reason "<why>" [--dry-run]
    python manage.py operator_cutoff team-keys <team_id> --reason "<why>" [--dry-run]
    python manage.py operator_cutoff mcp-connection <connection_id> --reason "<why>" [--dry-run]
    python manage.py operator_cutoff team-connections <team_id> --reason "<why>" [--dry-run]

    python manage.py operator_cutoff api-key <key_id_or_prefix> --reason "<why>" --show
    python manage.py operator_cutoff mcp-connection <connection_id> --reason "<why>" --show

`user`       sets `is_active=False` (simplejwt re-reads it on every
             request, so an access token stops working at once),
             blacklists the user's outstanding refresh tokens so the
             session cannot be renewed, and revokes every live API key
             the user holds (personal and team).
`api-key`    revokes one key, named by its id or by the display prefix
             shown in the key list (`gnos_ab12cd`). NEVER pass the key
             itself: it is not looked up that way and the argument is
             never echoed, but it would still land in shell history.
`team-keys`  revokes every live API key bound to the team, whoever holds
             it. Personal tokens are untouched, as they are when a member
             leaves (`revoke_team_api_keys`).
`mcp-connection`
             ends one connected AI app (OAuth): the Settings button's own function
             (`mcp_connections.revoke_connection`), so its tokens, refresh token and pending
             codes go and the next call is refused. The member can approve the app again.
`team-connections`
             ends every live connection that grants the team. A connection that also grants
             other teams is ended **whole** (all its teams), and the output says how many.
             Narrowing it instead would leave a possibly stolen token working.

`--show` (api-key, mcp-connection) changes nothing: it prints the owner's id, the team ids,
scope, last use and the addresses the security log holds for it, so triage needs no Django
shell. The look is itself audited (`operator.access_viewed`), and no row means no output.

Every subcommand needs `--reason`. `--dry-run` prints what would change and
writes nothing at all, no audit row included.

**Idempotent.** A target that is already cut off is reported as such and
writes no second event. A user who is inactive but still has a live key is
not "already cut off": the rest is done and recorded.

**No audit row, no cut-off.** The action and its event commit together;
if the event cannot be written the action is rolled back and the command
fails, so a re-run can be tried. (An operator who cannot wait can still
use the shell, and knows they are off the record.)

**Exit codes.** Non-zero (1) for an unknown target, a missing/blank
`--reason`, or a failure to write the audit row; argparse's own 2 for a
usage error. Zero for success, for a dry-run, and for "already done".

Prints ids and counts only: no emails, no key material, no tokens.
"""

from __future__ import annotations

import argparse
import getpass
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from origin.models.common.api_key_models import ApiKey
from origin.models.common.app_session_models import AppSession
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.models.common.team_models import TeamMaster
from origin.services.mcp_connections import revoke_connection
from origin.services.pii_mask import mask_email
from origin.services.security_events import record_security_event
from origin.services.session_tokens import end_other_sessions
from origin.services.team_membership import revoke_team_api_keys

User = get_user_model()

_REASON_MAX = 1000
# A team can hold many keys; the row lists the first of them and the total.
_KEY_IDS_MAX = 200
# `--show`: how far back, and how many addresses.
_SHOW_DAYS = 90
_SHOW_ADDRESSES_MAX = 20


def _operator() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def _uuid(raw: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw).strip())
    except (ValueError, AttributeError):
        raise CommandError(f"{what} must be a UUID.") from None


def _when(moment) -> str:
    return f"{moment:%Y-%m-%d %H:%M} UTC" if moment else "-"


def _clean_reason(raw: str) -> str:
    reason = (raw or "").strip()
    if not reason:
        raise CommandError("--reason must not be blank.")
    # Free text typed at a shell: an address in it would sit in the audit
    # row in plain (MIP-765).
    return mask_email(reason)[:_REASON_MAX]


class Command(BaseCommand):
    help = (
        "Incident response: cut off a user, API keys or connected AI apps and write an "
        "operator SecurityEvent."
    )

    def add_arguments(self, parser):
        common = self._common()
        sub = parser.add_subparsers(
            dest="target", metavar="{user,api-key,team-keys,mcp-connection,team-connections}"
        )
        sub.required = True
        p = sub.add_parser("user", parents=[common], help="Deactivate a user and end their access.")
        p.add_argument("user_id", help="The user's id (UUID).")
        p = sub.add_parser("api-key", parents=[self._common(show=True)], help="Revoke one API key.")
        p.add_argument("key", help="The key's id (UUID) or its display prefix (gnos_xxxxxx).")
        p = sub.add_parser("team-keys", parents=[common], help="Revoke every live key of a team.")
        p.add_argument("team_id", help="The team's id (UUID).")
        p = sub.add_parser(
            "mcp-connection",
            parents=[self._common(show=True)],
            help="Disconnect one connected AI app.",
        )
        p.add_argument("connection_id", help="The connection's id (UUID).")
        p = sub.add_parser(
            "team-connections",
            parents=[common],
            help="Disconnect every connected AI app that can use a team.",
        )
        p.add_argument("team_id", help="The team's id (UUID).")

    @staticmethod
    def _common(show: bool = False):
        common = argparse.ArgumentParser(add_help=False)
        common.add_argument("--reason", required=True, help="Why. Recorded in the audit row.")
        group = common.add_mutually_exclusive_group()
        group.add_argument(
            "--dry-run",
            action="store_true",
            help="Print what would change; change and record nothing.",
        )
        if show:
            group.add_argument(
                "--show",
                action="store_true",
                help="Print its owner, teams, scope, last use and addresses; change nothing.",
            )
        return common

    def handle(self, *args, **opts):
        reason = _clean_reason(opts["reason"])
        self.operator = _operator()
        self.reason = reason
        self.dry_run = bool(opts["dry_run"])
        target = opts["target"]
        show = bool(opts.get("show"))
        if target == "user":
            self._user(_uuid(opts["user_id"], "user_id"))
        elif target == "api-key":
            if show:
                self._show_key(self._find_key(opts["key"]))
            else:
                self._api_key(opts["key"])
        elif target == "team-keys":
            self._team_keys(_uuid(opts["team_id"], "team_id"))
        elif target == "mcp-connection":
            connection = self._find_connection(_uuid(opts["connection_id"], "connection_id"))
            if show:
                self._show_connection(connection)
            else:
                self._connection(connection)
        else:
            self._team_connections(_uuid(opts["team_id"], "team_id"))

    # -- helpers -----------------------------------------------------------

    def _say(self, line: str) -> None:
        self.stdout.write(("[dry-run] " if self.dry_run else "") + line)

    def _metadata(self, **extra) -> dict:
        return {"reason": self.reason, "operator": self.operator, **extra}

    def _record(self, action, **kwargs):
        event = record_security_event(
            action,
            actor_label=f"operator:{self.operator}",
            force_source=SecuritySource.OPERATOR,
            **kwargs,
        )
        if event is None:
            # Inside the caller's `atomic`, so raising undoes the action.
            raise CommandError(
                "The audit row could not be written, so nothing was changed. "
                "Check the logs for 'security.event write failed' and run it again."
            )
        return event

    # -- user --------------------------------------------------------------

    def _user(self, user_id: uuid.UUID) -> None:
        user = User._default_manager.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"No user with id {user_id}.")
        now = timezone.now()
        keys = list(ApiKey.objects.filter(user_id=user_id, revoked_at__isnull=True))
        tokens = list(
            OutstandingToken.objects.filter(
                user_id=user_id, expires_at__gt=now, blacklistedtoken__isnull=True
            )
        )
        phones = AppSession.objects.filter(user_id=user_id, expires_at__gt=now)
        phone_count = phones.count()
        if not user.is_active and not keys and not tokens and not phone_count:
            self._say(f"user {user_id}: already cut off (inactive, no live keys or sessions).")
            return
        was_active = bool(user.is_active)
        self._say(
            f"user {user_id}: "
            f"{'deactivate' if was_active else 'already inactive'}; "
            f"revoke {len(keys)} API key(s); blacklist {len(tokens)} refresh token(s); "
            f"sign out {phone_count} phone app(s)."
        )
        if self.dry_run:
            return
        with transaction.atomic():
            if was_active:
                User._default_manager.filter(pk=user_id).update(is_active=False)
            for key in keys:
                key.revoke()
            BlacklistedToken.objects.bulk_create(
                [BlacklistedToken(token=t) for t in tokens], ignore_conflicts=True
            )
            phones.delete()
            # Ends the access tokens already out, also after a later reactivation, and closes the
            # open sockets after commit (MIP-2241).
            end_other_sessions(user)
            event = self._record(
                SecurityAction.OPERATOR_USER_DEACTIVATED,
                target_type="user",
                target_id=user_id,
                metadata=self._metadata(
                    user_id=str(user_id),
                    was_active=was_active,
                    api_keys_revoked=len(keys),
                    api_key_ids=[str(k.id) for k in keys[:_KEY_IDS_MAX]],
                    refresh_tokens_blacklisted=len(tokens),
                    phone_sessions_ended=phone_count,
                ),
            )
        self.stdout.write(f"  recorded as security event {event.event_id}.")

    # -- one key -----------------------------------------------------------

    def _find_key(self, raw: str) -> ApiKey:
        raw = (raw or "").strip()
        try:
            key = ApiKey.objects.filter(pk=uuid.UUID(raw)).first()
        except ValueError:
            matches = list(ApiKey.objects.filter(prefix=raw)[:3]) if raw else []
            if len(matches) > 1:
                ids = ", ".join(str(k.id) for k in matches)
                raise CommandError(
                    f"That prefix matches several keys; use an id. Candidates: {ids}."
                )
            key = matches[0] if matches else None
        if key is None:
            # The argument is not echoed: it may be a key pasted by mistake.
            raise CommandError("No API key matches that id or prefix.")
        return key

    def _api_key(self, raw: str) -> None:
        key = self._find_key(raw)
        if key.revoked_at is not None:
            self._say(
                f"api key {key.id}: already revoked (at {key.revoked_at:%Y-%m-%d %H:%M} UTC)."
            )
            return
        self._say(f"api key {key.id} (owner {key.user_id}, team {key.team_id or '-'}): revoke.")
        if self.dry_run:
            return
        with transaction.atomic():
            key.revoke()
            event = self._record(
                SecurityAction.OPERATOR_API_KEY_REVOKED,
                team_id=key.team_id,
                target_type="api_key",
                target_id=key.id,
                target_label=f"{key.name} ({key.prefix})",
                metadata=self._metadata(
                    api_key_id=str(key.id),
                    owner_id=str(key.user_id),
                    team_id=str(key.team_id) if key.team_id else None,
                ),
            )
        self.stdout.write(f"  recorded as security event {event.event_id}.")

    # -- a team's keys -----------------------------------------------------

    def _team_keys(self, team_id: uuid.UUID) -> None:
        if not TeamMaster.objects.filter(team_id=team_id).exists():
            raise CommandError(f"No team with id {team_id}.")
        keys = list(ApiKey.objects.filter(team_id=team_id, revoked_at__isnull=True))
        if not keys:
            self._say(f"team {team_id}: already clear (no live team API keys).")
            return
        holders = sorted({k.user_id for k in keys}, key=str)
        self._say(f"team {team_id}: revoke {len(keys)} API key(s) held by {len(holders)} user(s).")
        if self.dry_run:
            return
        with transaction.atomic():
            # The same call a member leaving the team makes.
            revoked = sum(revoke_team_api_keys(team_id, uid, by="operator") for uid in holders)
            event = self._record(
                SecurityAction.OPERATOR_TEAM_KEYS_REVOKED,
                team_id=team_id,
                target_type="team",
                target_id=team_id,
                metadata=self._metadata(
                    team_id=str(team_id),
                    api_keys_revoked=revoked,
                    api_key_ids=[str(k.id) for k in keys[:_KEY_IDS_MAX]],
                    holder_ids=[str(u) for u in holders[:_KEY_IDS_MAX]],
                ),
            )
        self.stdout.write(f"  revoked {revoked}; recorded as security event {event.event_id}.")

    # -- connected AI apps -------------------------------------------------

    def _find_connection(self, connection_id: uuid.UUID) -> McpConnection:
        connection = (
            McpConnection.objects.select_related("user", "application")
            .filter(pk=connection_id)
            .first()
        )
        if connection is None:
            raise CommandError(f"No connected app with id {connection_id}.")
        return connection

    def _connection(self, connection: McpConnection) -> None:
        if connection.revoked_at is not None:
            self._say(
                f"mcp connection {connection.id}: already revoked "
                f"(at {connection.revoked_at:%Y-%m-%d %H:%M} UTC)."
            )
            return
        self._say(
            f"mcp connection {connection.id} (owner {connection.user_id}, "
            f"teams {len(connection.team_ids or [])}): disconnect."
        )
        if self.dry_run:
            return
        with transaction.atomic():
            revoke_connection(connection, metadata={"by": "operator"})
            event = self._record(
                SecurityAction.OPERATOR_MCP_CONNECTION_REVOKED,
                team_id=connection.default_team_id,
                target_type="mcp_connection",
                target_id=connection.id,
                target_label=connection.application.name or connection.application.client_id,
                metadata=self._metadata(
                    connection_id=str(connection.id),
                    owner_id=str(connection.user_id),
                    team_ids=list(connection.team_ids or [])[:_KEY_IDS_MAX],
                ),
            )
        self.stdout.write(f"  recorded as security event {event.event_id}.")

    def _team_connections(self, team_id: uuid.UUID) -> None:
        if not TeamMaster.objects.filter(team_id=team_id).exists():
            raise CommandError(f"No team with id {team_id}.")
        team = str(team_id)
        # Whoever holds it, member or not: what matters is that the token can still be
        # pointed at this team if they are let back in.
        connections = list(
            McpConnection.objects.select_related("user", "application")
            .filter(revoked_at__isnull=True)
            .filter(Q(default_team_id=team_id) | Q(team_ids__contains=[team]))
            .order_by("ts_created_at")
        )
        if not connections:
            self._say(f"team {team_id}: already clear (no live connected apps).")
            return
        holders = sorted({str(c.user_id) for c in connections})
        wider = sum(1 for c in connections if set(c.team_ids or []) - {team})
        self._say(
            f"team {team_id}: disconnect {len(connections)} app(s) of {len(holders)} user(s); "
            f"{wider} also grant other teams and are ended whole."
        )
        if self.dry_run:
            return
        with transaction.atomic():
            for connection in connections:
                revoke_connection(connection, metadata={"by": "operator"})
            event = self._record(
                SecurityAction.OPERATOR_TEAM_CONNECTIONS_REVOKED,
                team_id=team_id,
                target_type="team",
                target_id=team_id,
                metadata=self._metadata(
                    team_id=team,
                    connections_revoked=len(connections),
                    also_granted_other_teams=wider,
                    connection_ids=[str(c.id) for c in connections[:_KEY_IDS_MAX]],
                    holder_ids=holders[:_KEY_IDS_MAX],
                ),
            )
        self.stdout.write(
            f"  revoked {len(connections)}; recorded as security event {event.event_id}."
        )

    # -- --show ------------------------------------------------------------

    def _show_key(self, key: ApiKey) -> None:
        self._show(
            "api_key",
            key.id,
            key.team_id,
            [
                f"api key {key.id}",
                f"  owner: {key.user_id}",
                f"  team: {key.team_id or '- (personal key)'}",
                f"  scope: {key.scope}, may delete: {'yes' if key.allow_destructive else 'no'}",
                f"  created: {_when(key.ts_created_at)}, expires: {_when(key.expires_at)}",
                f"  last used: {_when(key.last_used_at)}",
                f"  revoked: {_when(key.revoked_at)}, suspended: {_when(key.suspended_at)}",
            ],
        )

    def _show_connection(self, connection: McpConnection) -> None:
        app = connection.application
        # The client chose its name: masked, and quoted so control characters show as text.
        name = mask_email(str(app.name or app.client_id))[:80]
        self._show(
            "mcp_connection",
            connection.id,
            connection.default_team_id,
            [
                f"mcp connection {connection.id}",
                f"  app (its own name): {name!r}",
                f"  owner: {connection.user_id}",
                f"  teams: {', '.join(connection.team_ids or []) or '-'} "
                f"(default {connection.default_team_id})",
                f"  scope: {connection.scope}, "
                f"may delete: {'yes' if connection.allow_destructive else 'no'}",
                f"  connected: {_when(connection.ts_created_at)}",
                f"  last used: {_when(connection.last_used_at)}",
                f"  revoked: {_when(connection.revoked_at)}, "
                f"suspended: {_when(connection.suspended_at)}",
            ],
        )

    def _show(self, target_type: str, target_id, team_id, lines: list[str]) -> None:
        since = timezone.now() - timedelta(days=_SHOW_DAYS)
        addresses = list(
            SecurityEvent.objects.filter(
                Q(api_key_id=target_id) | Q(target_type=target_type, target_id=str(target_id)),
                ts_created_at__gte=since,
                ip__isnull=False,
            )
            .exclude(source=SecuritySource.OPERATOR)
            .values("ip")
            .annotate(rows=Count("event_id"), last=Max("ts_created_at"))
            .order_by("-last")[: _SHOW_ADDRESSES_MAX + 1]
        )
        # No team on the row: it is the operator's trail, not an entry in a member's log.
        self._record(
            SecurityAction.OPERATOR_ACCESS_VIEWED,
            target_type=target_type,
            target_id=target_id,
            metadata=self._metadata(view="show", team_id=str(team_id) if team_id else None),
        )
        for line in lines:
            self.stdout.write(line)
        more = len(addresses) > _SHOW_ADDRESSES_MAX
        self.stdout.write(
            f"  addresses in the security log, last {_SHOW_DAYS} days "
            f"(a use is logged once per address and hour):"
        )
        if not addresses:
            self.stdout.write("    none recorded")
        for row in addresses[:_SHOW_ADDRESSES_MAX]:
            self.stdout.write(f"    {row['ip']}  rows={row['rows']}  last={_when(row['last'])}")
        if more:
            self.stdout.write(f"    (more than {_SHOW_ADDRESSES_MAX}; the newest are shown)")
