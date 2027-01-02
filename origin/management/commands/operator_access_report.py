"""`python manage.py operator_access_report` — what did a leaked key or app do (MIP-2640).

    python manage.py operator_access_report api-key <key_id_or_prefix> --reason "<why>"
    python manage.py operator_access_report mcp-connection <connection_id> --reason "<why>"
        [--since 2026-11-28T15:00] [--until 2026-11-29T00:00]      (UTC; default the last 7 days)

A breach notice needs "what was read". This gathers what Genos recorded about ONE credential:

* the agent call log (`AgentCall`: MCP tool calls, and an API key's reads over REST): counts by
  hour, by tool and outcome and by kind of item, and the distinct item ids the calls named;
* the security log (`SecurityEvent`): counts by hour and action, and the addresses.

**Ids and counts only**: no title, text, query, email or key material is read or printed, because
neither table holds any (the addresses are the security log's own). It says at the end what it
cannot tell. It changes nothing; the look is itself recorded (`operator.access_viewed`, on no
team), and no record means no report. A key or connection whose row is already gone can still be
named by its id.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from origin.management.commands import operator_cutoff
from origin.models.common.agent_call_models import OP_READ, OUTCOME_OK, AgentCall
from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.services import agent_calls
from origin.services.security_events import record_security_event

_DEFAULT_DAYS = 7
# Per kind of item, and addresses: a longer list says how many more there are.
_IDS_MAX = 500
_ADDRESSES_MAX = 50

NOT_COVERED = (
    "REST reads (the tools named rest_*) are recorded since the release of MIP-3102 (December "
    "2026); an earlier one left only the security log's 'api_key.used' (once per key, address and "
    "hour).",
    "A tool call records at most 10 item ids, and a list or search call records no ids for what "
    "it returned. Search text, arguments and results are never stored.",
    "Reading the same item again within 10 minutes is one row, and over REST so is the same list: "
    "`rows` is not a count of calls.",
    "The agent call log goes back to the day AGENT_CALL_LOG was switched on, at most 90 days; a row "
    "that could not be written is missing; a change made over REST is not in it (it is in the "
    "item's own history); a deleted account's rows are gone.",
    "A refused or rate-limited request over REST, and a request that never authenticated, are not "
    "calls here.",
    "So: unless these rows show otherwise, assume everything the credential's owner could see.",
)


def _parse_time(raw: str, flag: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw.strip())
    except ValueError:
        raise CommandError(f"{flag} must be an ISO date or date-time, e.g. 2026-11-29T02:00.")
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _hour(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%Y-%m-%d %H}:00"


class Command(BaseCommand):
    help = "Incident response: counts of what one API key or connected app did (ids only)."

    def add_arguments(self, parser):
        parser.add_argument("kind", choices=("api-key", "mcp-connection"))
        parser.add_argument("target", help="The key's id or prefix, or the connection's id.")
        parser.add_argument("--reason", required=True, help="Why. Recorded in the audit row.")
        parser.add_argument("--since", help="Start, UTC (ISO). Default: 7 days before --until.")
        parser.add_argument("--until", help="End, UTC (ISO). Default: now.")

    def handle(self, *args, **opts):
        reason = operator_cutoff._clean_reason(opts["reason"])
        until = _parse_time(opts["until"], "--until") if opts["until"] else datetime.now(UTC)
        since = (
            _parse_time(opts["since"], "--since")
            if opts["since"]
            else until - timedelta(days=_DEFAULT_DAYS)
        )
        if since >= until:
            raise CommandError("--since must be before --until.")
        kind = opts["kind"]
        target_id, owner = self._target(kind, opts["target"])
        target_type = "api_key" if kind == "api-key" else "mcp_connection"

        calls = list(
            AgentCall.objects.filter(
                credential_id=str(target_id), ts__gte=since, ts__lt=until
            ).values("ts", "tool", "op", "outcome", "targets", "count", "result_chars")
        )
        events = list(
            SecurityEvent.objects.filter(
                Q(api_key_id=target_id) | Q(target_type=target_type, target_id=str(target_id)),
                ts_created_at__gte=since,
                ts_created_at__lt=until,
            )
            # Not the operator's own looks; what support did to it (ended, disconnected) stays.
            .exclude(action=SecurityAction.OPERATOR_ACCESS_VIEWED)
            .values("ts_created_at", "action", "ip")
        )
        if owner is None and not calls and not events:
            raise CommandError("Nothing exists or was recorded for that id in this window.")

        # No audit row, no report: recorded before anything is printed.
        operator = operator_cutoff._operator()
        row = record_security_event(
            SecurityAction.OPERATOR_ACCESS_VIEWED,
            actor_label=f"operator:{operator}",
            force_source=SecuritySource.OPERATOR,
            target_type=target_type,
            target_id=target_id,
            metadata={
                "reason": reason,
                "operator": operator,
                "view": "report",
                "since": since.isoformat(),
                "until": until.isoformat(),
            },
        )
        if row is None:
            raise CommandError("The audit row could not be written, so nothing is shown.")

        say = self.stdout.write
        say(f"{kind} {target_id} (owner {owner or 'unknown: the row no longer exists'})")
        say(f"window: {since:%Y-%m-%d %H:%M} to {until:%Y-%m-%d %H:%M} UTC")
        say(f"recorded as security event {row.event_id}")
        self._calls(calls)
        self._events(events)
        say("\nNot covered:")
        for line in NOT_COVERED:
            say(f"  - {line}")

    def _target(self, kind: str, raw: str) -> tuple[uuid.UUID, uuid.UUID | None]:
        """(id, owner id). The owner is None when the row is gone but the id is well formed."""
        if kind == "api-key":
            try:
                target_id = uuid.UUID(raw.strip())
            except ValueError:
                # By prefix: the key must still exist. The argument is never echoed.
                key = operator_cutoff.Command()._find_key(raw)
                return key.id, key.user_id
            key = ApiKey.objects.filter(pk=target_id).first()
            return target_id, key.user_id if key else None
        target_id = operator_cutoff._uuid(raw, "connection_id")
        connection = McpConnection.objects.filter(pk=target_id).first()
        return target_id, connection.user_id if connection else None

    def _calls(self, calls: list[dict]) -> None:
        say = self.stdout.write
        say("\nAgent call log (MCP tool calls, and REST reads as rest_*)")
        if not agent_calls.enabled():
            say("  note: AGENT_CALL_LOG is off here now, so calls are not being recorded.")
        if not calls:
            say("  no rows in this window")
            return
        by_hour: dict[str, Counter] = defaultdict(Counter)
        by_tool: dict[tuple[str, str], Counter] = defaultdict(Counter)
        ids: dict[str, set[str]] = defaultdict(set)
        naming: Counter = Counter()
        for call in calls:
            # `count` on a collapsed read is how often it was read; elsewhere items or hits.
            repeats = (
                call["count"]
                if call["tool"] in agent_calls.REST_TOOLS
                or (
                    call["op"] == OP_READ
                    and call["outcome"] == OUTCOME_OK
                    and len(call["targets"]) == 1
                )
                else 1
            )
            hour = by_hour[_hour(call["ts"])]
            hour["rows"] += 1
            hour["reads"] += repeats
            hour["not_ok"] += call["outcome"] != OUTCOME_OK
            hour["chars"] += call["result_chars"]
            tool = by_tool[call["tool"], call["outcome"]]
            tool["rows"] += 1
            tool["reads"] += repeats
            for kind in {t.get("type") for t in call["targets"]}:
                naming[kind] += 1
            for item in call["targets"]:
                ids[str(item.get("type"))].add(str(item.get("id")))
        say(f"  {len(calls)} rows")
        say("  by hour (UTC): rows, calls (repeats counted), not ok, result characters")
        for hour, c in sorted(by_hour.items()):
            say(f"    {hour}  {c['rows']}  {c['reads']}  {c['not_ok']}  {c['chars']}")
        say("  by tool and outcome: rows, calls (repeats counted)")
        for (tool, outcome), c in sorted(by_tool.items()):
            say(f"    {tool}  {outcome}  {c['rows']}  {c['reads']}")
        say("  items named, by kind (distinct ids; rows naming the kind)")
        if not ids:
            say("    none")
        for kind, found in sorted(ids.items()):
            shown = sorted(found, key=lambda v: (len(v), v))
            more = f" (+{len(shown) - _IDS_MAX} more)" if len(shown) > _IDS_MAX else ""
            say(f"    {kind}: {len(found)} ids, {naming[kind]} rows")
            say(f"      {', '.join(shown[:_IDS_MAX])}{more}")

    def _events(self, events: list[dict]) -> None:
        say = self.stdout.write
        say("\nSecurity log")
        if not events:
            say("  no rows in this window")
            return
        by_hour = Counter((_hour(e["ts_created_at"]), e["action"]) for e in events)
        addresses = Counter(e["ip"] for e in events if e["ip"])
        say("  by hour (UTC) and action: rows")
        for (hour, action), count in sorted(by_hour.items()):
            say(f"    {hour}  {action}  {count}")
        say("  addresses (rows); a use is logged once per address and hour")
        if not addresses:
            say("    none recorded")
        for address, count in addresses.most_common(_ADDRESSES_MAX):
            say(f"    {address}  {count}")
        if len(addresses) > _ADDRESSES_MAX:
            say(f"    (+{len(addresses) - _ADDRESSES_MAX} more addresses)")
