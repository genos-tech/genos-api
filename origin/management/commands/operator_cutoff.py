"""`python manage.py operator_cutoff` — cut a user, API keys, AI apps or webhooks off, with an audit
row (MIP-865, MIP-2638).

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
    python manage.py operator_cutoff webhooks <team_id> --reason "<why>" [--dry-run]

    python manage.py operator_cutoff user <user_id> --reason "<why>" --show
    python manage.py operator_cutoff api-key <key_id_or_prefix> --reason "<why>" --show
    python manage.py operator_cutoff mcp-connection <connection_id> --reason "<why>" --show
    python manage.py operator_cutoff find-webhooks <host> --reason "<why>"
    ... api-key | team-keys | mcp-connection | team-connections | webhooks ... --notify
    ... the same five ... --notify-only [--to <user_id>] [--dry-run]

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

`webhooks` switches off every active webhook of the team, after printing them (id, host, events,
maker; never the address, whose path often holds a secret). The team's Security log shows each one
as paused by support, and so does the webhook in Settings. There is no switching on again: a manager
who still needs one adds it again (MIP-3805).

`--show` (api-key, mcp-connection) changes nothing: it prints the owner's id, the team ids,
scope, last use and the addresses the security log holds for it, so triage needs no Django
shell. `user --show` lists that person's live keys and connected apps. `find-webhooks` says which
teams have a webhook that sends to a host. Each look is itself audited (`operator.access_viewed`),
and no row means no output.

**The person it was done to sees it.** A key revoked here also writes a row with no team, aimed at
its holder, which is what their own security log lists. A disconnected app's own row is marked as
support's.

**`--notify` also emails them** (`support_cutoff_mail`): the holder of the key or app, or the
team's owner for webhooks. Off unless given, so the mail can be held while the incident is looked
into.

**`--notify-only` sends that mail later and never cuts anything**, whatever has been added or
connected since. It mails for what support's cut took, with that cut's date: the one key or app
named, or, for `team-keys`, `team-connections` and `webhooks`, the latest team-wide cut (one key or
app cut on its own is re-sent with `api-key` or `mcp-connection`). `--dry-run` says who would get
it; `--to <user_id>` (repeatable) mails only those people, for instance after a failed send.
Nothing records that a mail was sent, so a second run sends it again.

`--notify` is not for sending later: a run with it also cuts off whatever is live by then, and
mails for that.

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
`--reason`, a failure to write the audit row, or a `--notify` mail that could not be sent (the
cut-off stands); argparse's own 2 for a
usage error. Zero for success, for a dry-run, and for "already done".

Prints ids, counts and a webhook's host only: no emails, no key material, no tokens.
"""

from __future__ import annotations

import argparse
import getpass
import uuid
from datetime import timedelta

import idna
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apis.request_id import describe_exception
from origin.models.common.api_key_models import ApiKey
from origin.models.common.app_session_models import AppSession
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.models.common.team_models import TeamMaster
from origin.models.common.webhook_models import WebhookEndpoint
from origin.services import support_cutoff_mail
from origin.services.api_keys import key_label
from origin.services.mcp_connections import revoke_connection
from origin.services.pii_mask import mask_email
from origin.services.security_events import record_security_event
from origin.services.session_tokens import end_other_sessions
from origin.services.team_membership import revoke_team_api_keys
from origin.services.webhook_reach import host_of

User = get_user_model()

_REASON_MAX = 1000
# A user can hold many keys; their row lists the first of them and the total. A team-wide row
# lists every id, because `--notify-only` reads them back.
_KEY_IDS_MAX = 200
# `--show`: how far back, and how many addresses.
_SHOW_DAYS = 90
_SHOW_ADDRESSES_MAX = 20
# Webhook rows with no `cut` value: those this close to the newest one are the same run's.
_ONE_RUN = timedelta(minutes=1)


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


def _ascii_host(host: str) -> str:
    """The host in one spelling: lower case, `xn--` for every label with non-English letters or
    symbols, no trailing dot. Label by label and with no validity rules, so an odd label (an
    underscore, an emoji) is still compared rather than missed."""
    host = (host or "").strip().lower()
    try:
        host = idna.uts46_remap(host, std3_rules=False, transitional=False)
    except idna.IDNAError:
        pass
    return ".".join(
        label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii")
        for label in host.rstrip(".").split(".")
    )


class Command(BaseCommand):
    help = (
        "Incident response: cut off a user, API keys or connected AI apps and write an "
        "operator SecurityEvent."
    )

    def add_arguments(self, parser):
        common = self._common(notify=True)
        sub = parser.add_subparsers(
            dest="target",
            metavar=(
                "{user,api-key,team-keys,mcp-connection,team-connections,webhooks,find-webhooks}"
            ),
        )
        sub.required = True
        p = sub.add_parser(
            "user",
            parents=[self._common(show=True)],
            help="Deactivate a user and end their access.",
        )
        p.add_argument("user_id", help="The user's id (UUID).")
        p = sub.add_parser(
            "api-key", parents=[self._common(show=True, notify=True)], help="Revoke one API key."
        )
        p.add_argument("key", help="The key's id (UUID) or its display prefix (gnos_xxxxxx).")
        p = sub.add_parser("team-keys", parents=[common], help="Revoke every live key of a team.")
        p.add_argument("team_id", help="The team's id (UUID).")
        p = sub.add_parser(
            "mcp-connection",
            parents=[self._common(show=True, notify=True)],
            help="Disconnect one connected AI app.",
        )
        p.add_argument("connection_id", help="The connection's id (UUID).")
        p = sub.add_parser(
            "team-connections",
            parents=[common],
            help="Disconnect every connected AI app that can use a team.",
        )
        p.add_argument("team_id", help="The team's id (UUID).")
        p = sub.add_parser(
            "webhooks", parents=[common], help="Switch off every active webhook of a team."
        )
        p.add_argument("team_id", help="The team's id (UUID).")
        # Reads only, so no --dry-run.
        p = sub.add_parser("find-webhooks", help="Which teams have a webhook to a host.")
        p.add_argument("host", help="The host name only, never the whole address.")
        p.add_argument("--reason", required=True, help="Why. Recorded in the audit row.")

    @staticmethod
    def _common(show: bool = False, notify: bool = False):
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
                help="Print what there is to know about it; change nothing.",
            )
        if notify:
            mail = common.add_mutually_exclusive_group()
            mail.add_argument(
                "--notify",
                action="store_true",
                help="Also email the person it is done to (the team owner for webhooks).",
            )
            mail.add_argument(
                "--notify-only",
                action="store_true",
                help="Only send that email, for what support already cut off; never cuts.",
            )
            common.add_argument(
                "--to",
                action="append",
                metavar="USER_ID",
                help="With --notify-only: email only this person (repeatable).",
            )
        return common

    def handle(self, *args, **opts):
        reason = _clean_reason(opts["reason"])
        self.operator = _operator()
        self.reason = reason
        self.dry_run = bool(opts.get("dry_run"))
        self.notify = bool(opts.get("notify"))
        notify_only = bool(opts.get("notify_only"))
        self.only = {_uuid(raw, "--to") for raw in opts.get("to") or []}
        target = opts["target"]
        show = bool(opts.get("show"))
        if show and (self.notify or notify_only):
            raise CommandError("--show changes nothing, so there is nothing to --notify about.")
        if self.only and not notify_only:
            raise CommandError("--to goes with --notify-only.")
        # Its own way out: nothing below this line that cuts is reached.
        if notify_only:
            self._notify_only(target, opts)
        elif target == "user":
            user_id = _uuid(opts["user_id"], "user_id")
            if show:
                self._show_user(user_id)
            else:
                self._user(user_id)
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
        elif target == "team-connections":
            self._team_connections(_uuid(opts["team_id"], "team_id"))
        elif target == "webhooks":
            self._webhooks(_uuid(opts["team_id"], "team_id"))
        else:
            self._find_webhooks(opts["host"])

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

    def _tell_holder(self, key: ApiKey) -> None:
        """The row the holder's own security log lists: no team, aimed at their account. The row
        that names the key and team is the team's, or nobody's for a personal key."""
        self._record(
            SecurityAction.OPERATOR_API_KEY_REVOKED,
            target_type="user",
            target_id=key.user_id,
            target_label=key_label(key),
            metadata=self._metadata(api_key_id=str(key.id), notice_to="holder"),
        )

    def _mail(self, kind: str, notices: list, team_name: str = "") -> None:
        """`notices` is `[(user_id, labels, when)]`. Run after the cut-off has committed."""
        if self.only:
            for user_id in sorted(self.only - {n[0] for n in notices}, key=str):
                self._say(f"  no email to user {user_id}: nothing of theirs in that cut.")
            notices = [n for n in notices if n[0] in self.only]
        failed = 0
        for user_id, labels, when in notices:
            user = User._default_manager.filter(pk=user_id, is_active=True).first()
            if user is None or not user.email:
                self._say(f"  no email to user {user_id}: inactive account or no address.")
                continue
            if self.dry_run:
                self._say(f"  would email user {user_id}.")
                continue
            try:
                support_cutoff_mail.send(
                    user, kind=kind, labels=labels, when=when, team_name=team_name
                )
            except Exception as exc:  # noqa: BLE001 - one failed mail does not stop the others
                failed += 1
                # The type only: a mail error's text can quote the address.
                self.stderr.write(f"  email to user {user_id} NOT sent: {describe_exception(exc)}")
            else:
                self.stdout.write(f"  emailed user {user_id}.")
        if failed:
            raise CommandError(
                f"The cut-off stands, but {failed} email(s) were not sent. Send them with "
                "--notify-only (add --to <user id> for each one above); it cuts nothing."
            )

    def _cut_by_support(self, target_type: str, item, *actions) -> bool:
        """Whether the key or app is off because support cut it: a support row written at or after
        the moment it went off. An app connected again and then disconnected by its owner has a
        support row too, but an older one."""
        return SecurityEvent.objects.filter(
            source=SecuritySource.OPERATOR,
            action__in=actions,
            target_type=target_type,
            target_id=str(item.id),
            ts_created_at__gte=item.revoked_at,
        ).exists()

    def _last_team_cut(self, model, action, team_id, key: str) -> list:
        """The rows the latest team-wide cut of this kind took, as they stand now. Whatever was
        connected again since is live, or went off after that cut's record: neither is listed."""
        row = (
            SecurityEvent.objects.filter(action=action, team_id=team_id)
            .order_by("-event_id")
            .first()
        )
        if row is None:
            return []
        ids = (row.metadata or {}).get(key) or []
        return list(model.objects.filter(pk__in=ids, revoked_at__lte=row.ts_created_at))

    # -- the mail on its own (`--notify-only`, or `--notify` once nothing is left to cut) --------

    def _notify_only(self, target: str, opts: dict) -> None:
        if target == "api-key":
            key = self._find_key(opts["key"])
            if key.revoked_at is None:
                self._say(f"api key {key.id}: not revoked, so there is nothing to tell.")
            else:
                self._resend_key(key)
        elif target == "mcp-connection":
            connection = self._find_connection(_uuid(opts["connection_id"], "connection_id"))
            if connection.revoked_at is None:
                self._say(
                    f"mcp connection {connection.id}: not revoked, so there is nothing to tell."
                )
            else:
                self._resend_connection(connection)
        elif target == "team-keys":
            self._resend_team_keys(self._team(opts["team_id"]).team_id)
        elif target == "team-connections":
            self._resend_team_connections(self._team(opts["team_id"]).team_id)
        else:
            self._resend_webhooks(self._team(opts["team_id"]))

    def _resend_key(self, key: ApiKey) -> None:
        if self._cut_by_support(
            "api_key",
            key,
            SecurityAction.OPERATOR_API_KEY_REVOKED,
            SecurityAction.API_KEY_REVOKED,
        ):
            self._mail(support_cutoff_mail.KIND_API_KEY, self._key_notices([key]))
        else:
            self._say("  no record that support revoked it, so no email.")

    def _resend_connection(self, connection: McpConnection) -> None:
        if self._cut_by_support(
            "mcp_connection",
            connection,
            SecurityAction.OPERATOR_MCP_CONNECTION_REVOKED,
            SecurityAction.MCP_DISCONNECTED,
        ):
            self._mail(support_cutoff_mail.KIND_CONNECTION, self._connection_notices([connection]))
        else:
            self._say("  no record that support disconnected it, so no email.")

    def _resend_team_keys(self, team_id) -> None:
        cut = self._last_team_cut(
            ApiKey, SecurityAction.OPERATOR_TEAM_KEYS_REVOKED, team_id, "api_key_ids"
        )
        if not cut:
            self._say("  support's last team-wide cut left nothing to tell, so no email.")
        self._mail(support_cutoff_mail.KIND_API_KEY, self._key_notices(cut))

    def _resend_team_connections(self, team_id) -> None:
        cut = self._last_team_cut(
            McpConnection,
            SecurityAction.OPERATOR_TEAM_CONNECTIONS_REVOKED,
            team_id,
            "connection_ids",
        )
        if not cut:
            self._say("  support's last team-wide cut left nothing to tell, so no email.")
        self._mail(support_cutoff_mail.KIND_CONNECTION, self._connection_notices(cut))

    def _resend_webhooks(self, team: TeamMaster) -> None:
        """The webhooks of support's latest switch-off only, not of every one before it."""
        rows = list(
            SecurityEvent.objects.filter(
                team_id=team.team_id,
                action=SecurityAction.WEBHOOK_PAUSED,
                source=SecuritySource.OPERATOR,
            ).order_by("-event_id")
        )
        # One run writes one `cut` value on all its rows. Rows from before it have none.
        paused = {}
        if rows:
            newest, latest = rows[0], (rows[0].metadata or {}).get("cut")
            paused = {
                r.target_id: r.ts_created_at
                for r in rows
                if (r.metadata or {}).get("cut") == latest
                and (latest or newest.ts_created_at - r.ts_created_at <= _ONE_RUN)
            }
        off = [
            e
            for e in WebhookEndpoint.objects.filter(team_id=team.team_id, is_active=False)
            if str(e.pk) in paused and e.disabled_at and e.disabled_at <= paused[str(e.pk)]
        ]
        self._mail_webhooks(team, off)

    def _team(self, raw: str) -> TeamMaster:
        team_id = _uuid(raw, "team_id")
        team = TeamMaster.objects.filter(team_id=team_id).first()
        if team is None:
            raise CommandError(f"No team with id {team_id}.")
        return team

    def _key_notices(self, keys: list) -> list:
        """One mail per holder, naming their keys."""
        held: dict = {}
        for key in keys:
            held.setdefault(key.user_id, []).append(key)
        return [
            (user_id, [key_label(k) for k in mine], max(k.revoked_at for k in mine))
            for user_id, mine in held.items()
        ]

    def _connection_notices(self, connections: list) -> list:
        held: dict = {}
        for connection in connections:
            held.setdefault(connection.user_id, []).append(connection)
        return [
            (
                user_id,
                # The client chose its name: never let an address in it into a mail or a screen.
                [mask_email(str(c.application.name or c.application.client_id)) for c in mine],
                max(c.revoked_at for c in mine),
            )
            for user_id, mine in held.items()
        ]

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
            if self.notify:
                self._resend_key(key)
            return
        self._say(f"api key {key.id} (owner {key.user_id}, team {key.team_id or '-'}): revoke.")
        if self.dry_run:
            if self.notify:
                self._mail(support_cutoff_mail.KIND_API_KEY, [(key.user_id, [], None)])
            return
        with transaction.atomic():
            key.revoke()
            event = self._record(
                SecurityAction.OPERATOR_API_KEY_REVOKED,
                team_id=key.team_id,
                target_type="api_key",
                target_id=key.id,
                target_label=key_label(key),
                metadata=self._metadata(
                    api_key_id=str(key.id),
                    owner_id=str(key.user_id),
                    team_id=str(key.team_id) if key.team_id else None,
                ),
            )
            self._tell_holder(key)
        self.stdout.write(f"  recorded as security event {event.event_id}.")
        if self.notify:
            self._mail(support_cutoff_mail.KIND_API_KEY, self._key_notices([key]))

    # -- a team's keys -----------------------------------------------------

    def _team_keys(self, team_id: uuid.UUID) -> None:
        self._team(team_id)
        keys = list(ApiKey.objects.filter(team_id=team_id, revoked_at__isnull=True))
        if not keys:
            self._say(f"team {team_id}: already clear (no live team API keys).")
            if self.notify:
                self._resend_team_keys(team_id)
            return
        holders = sorted({k.user_id for k in keys}, key=str)
        self._say(f"team {team_id}: revoke {len(keys)} API key(s) held by {len(holders)} user(s).")
        if self.dry_run:
            if self.notify:
                self._mail(support_cutoff_mail.KIND_API_KEY, [(u, [], None) for u in holders])
            return
        with transaction.atomic():
            # The same call a member leaving the team makes.
            revoked = sum(revoke_team_api_keys(team_id, uid, by="operator") for uid in holders)
            for key in keys:
                self._tell_holder(key)
            event = self._record(
                SecurityAction.OPERATOR_TEAM_KEYS_REVOKED,
                team_id=team_id,
                target_type="team",
                target_id=team_id,
                metadata=self._metadata(
                    team_id=str(team_id),
                    api_keys_revoked=revoked,
                    api_key_ids=[str(k.id) for k in keys],
                    holder_ids=[str(u) for u in holders[:_KEY_IDS_MAX]],
                ),
            )
        self.stdout.write(f"  revoked {revoked}; recorded as security event {event.event_id}.")
        if self.notify:
            cut = list(ApiKey.objects.filter(pk__in=[k.id for k in keys]))
            self._mail(support_cutoff_mail.KIND_API_KEY, self._key_notices(cut))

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
            if self.notify:
                self._resend_connection(connection)
            return
        self._say(
            f"mcp connection {connection.id} (owner {connection.user_id}, "
            f"teams {len(connection.team_ids or [])}): disconnect."
        )
        if self.dry_run:
            if self.notify:
                self._mail(support_cutoff_mail.KIND_CONNECTION, [(connection.user_id, [], None)])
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
        if self.notify:
            self._mail(support_cutoff_mail.KIND_CONNECTION, self._connection_notices([connection]))

    def _team_connections(self, team_id: uuid.UUID) -> None:
        self._team(team_id)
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
            if self.notify:
                self._resend_team_connections(team_id)
            return
        holders = sorted({str(c.user_id) for c in connections})
        wider = sum(1 for c in connections if set(c.team_ids or []) - {team})
        self._say(
            f"team {team_id}: disconnect {len(connections)} app(s) of {len(holders)} user(s); "
            f"{wider} also grant other teams and are ended whole."
        )
        if self.dry_run:
            if self.notify:
                self._mail(support_cutoff_mail.KIND_CONNECTION, [(u, [], None) for u in holders])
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
                    connection_ids=[str(c.id) for c in connections],
                    holder_ids=holders[:_KEY_IDS_MAX],
                ),
            )
        self.stdout.write(
            f"  revoked {len(connections)}; recorded as security event {event.event_id}."
        )
        if self.notify:
            self._mail(support_cutoff_mail.KIND_CONNECTION, self._connection_notices(connections))

    # -- webhooks ----------------------------------------------------------

    def _webhook_line(self, endpoint: WebhookEndpoint) -> str:
        # The host only: the path and query of a webhook address often hold a secret.
        return (
            f"  {endpoint.id}  {host_of(endpoint.url)!r}  "
            f"{'active' if endpoint.is_active else 'off'}  "
            f"events: {', '.join(endpoint.events or []) or '-'}  "
            f"added by {endpoint.created_by_id or '-'} on {_when(endpoint.ts_created_at)}"
        )

    def _webhooks(self, team_id: uuid.UUID) -> None:
        team = self._team(team_id)
        endpoints = list(
            WebhookEndpoint.objects.filter(team_id=team_id).order_by("ts_created_at", "id")
        )
        active = [e for e in endpoints if e.is_active]
        for endpoint in endpoints:
            self._say(self._webhook_line(endpoint))
        if not active:
            self._say(f"team {team_id}: already clear (no active webhooks).")
            if self.notify:
                self._resend_webhooks(team)
            return
        self._say(f"team {team_id}: switch off {len(active)} webhook(s).")
        if self.dry_run:
            if self.notify:
                self._mail(support_cutoff_mail.KIND_WEBHOOK, [(team.owner_id, [], None)])
            return
        cut = str(uuid.uuid4())
        with transaction.atomic():
            switched = []
            for endpoint in active:
                # Somebody else may switch it off meanwhile: then there is nothing to record.
                if not WebhookEndpoint.objects.filter(pk=endpoint.pk, is_active=True).update(
                    is_active=False, disabled_at=timezone.now()
                ):
                    continue
                switched.append(endpoint.pk)
                # The team's log shows it, and `source` is what says "support" to its readers.
                self._record(
                    SecurityAction.WEBHOOK_PAUSED,
                    team_id=team_id,
                    target_type="webhook",
                    target_id=endpoint.pk,
                    target_label=host_of(endpoint.url),
                    metadata=self._metadata(team_id=str(team_id), cut=cut),
                )
        self.stdout.write(f"  switched off {len(switched)}; each is in the team's security log.")
        if self.notify:
            self._mail_webhooks(team, list(WebhookEndpoint.objects.filter(pk__in=switched)))

    def _mail_webhooks(self, team: TeamMaster, off: list) -> None:
        """The team's owner hears of it, by host."""
        if not off:
            self._say("  support switched none off, so no email.")
            return
        self._mail(
            support_cutoff_mail.KIND_WEBHOOK,
            [(team.owner_id, [host_of(e.url) for e in off], max(e.disabled_at for e in off))],
            team_name=team.team_name,
        )

    def _find_webhooks(self, raw: str) -> None:
        host = (raw or "").strip().lower().rstrip(".")
        # Not echoed: a pasted address may carry a secret.
        # A port is refused too: stored hosts have none, so it would find nothing and say so.
        if not host or any(c in host for c in "/?#@: "):
            raise CommandError("Pass the host name only, such as hooks.example.com.")
        wanted = _ascii_host(host)
        found = []
        # Every row, compared in one spelling: a database text match would miss a host stored with
        # non-English letters when it is asked for in its `xn--` form, or the other way round.
        for endpoint in WebhookEndpoint.objects.order_by(
            "team_id", "ts_created_at", "id"
        ).iterator():
            stored = _ascii_host(host_of(endpoint.url))
            if stored == wanted or stored.endswith(f".{wanted}"):
                found.append(endpoint)
        self._record(
            SecurityAction.OPERATOR_ACCESS_VIEWED,
            target_type="webhook_host",
            target_id=host,
            metadata=self._metadata(view="find-webhooks", found=len(found)),
        )
        teams = {e.team_id for e in found}
        self.stdout.write(f"{len(found)} webhook(s) of {len(teams)} team(s) send to {host!r}.")
        for endpoint in found:
            self.stdout.write(f"team {endpoint.team_id}{self._webhook_line(endpoint)}")

    # -- --show ------------------------------------------------------------

    def _show_user(self, user_id: uuid.UUID) -> None:
        user = User._default_manager.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"No user with id {user_id}.")
        now = timezone.now()
        keys = list(
            ApiKey.objects.filter(user_id=user_id, revoked_at__isnull=True)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .order_by("ts_created_at", "id")
        )
        connections = list(
            McpConnection.objects.select_related("application")
            .filter(user_id=user_id, revoked_at__isnull=True)
            .order_by("ts_created_at", "id")
        )
        # Not `target_type="user"`: that is what the person's own security log lists.
        self._record(
            SecurityAction.OPERATOR_ACCESS_VIEWED,
            target_type="user_credentials",
            target_id=user_id,
            metadata=self._metadata(view="user", keys=len(keys), connections=len(connections)),
        )
        self.stdout.write(f"user {user_id}: {'active' if user.is_active else 'inactive'}")
        self.stdout.write(f"  API keys not revoked or expired: {len(keys)}")
        for key in keys:
            self.stdout.write(
                f"    {key.id}  {key.prefix}  team {key.team_id or '- (personal)'}  "
                f"scope {key.scope}{', may delete' if key.allow_destructive else ''}  "
                f"last used (to the hour) {_when(key.last_used_at)}"
                f"{f', paused {_when(key.suspended_at)}' if key.suspended_at else ''}"
            )
        self.stdout.write(f"  connected AI apps: {len(connections)}")
        for connection in connections:
            app = connection.application
            # The client chose its name: masked, and quoted so control characters show as text.
            name = mask_email(str(app.name or app.client_id))[:80]
            self.stdout.write(
                f"    {connection.id}  {name!r}  "
                f"teams {', '.join(connection.team_ids or []) or '-'}  "
                f"scope {connection.scope}"
                f"{', may delete' if connection.allow_destructive else ''}  "
                f"last used (to the hour) {_when(connection.last_used_at)}"
                f"{f', paused {_when(connection.suspended_at)}' if connection.suspended_at else ''}"
            )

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
                f"  last used (to the hour): {_when(key.last_used_at)}",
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
                f"  last used (to the hour): {_when(connection.last_used_at)}",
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
