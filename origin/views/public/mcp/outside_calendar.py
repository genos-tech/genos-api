"""When a calendar write from a connected app reaches people outside the team.

An event puts its title, place and description into the calendar of every guest. Like sharing a note
or adding a member it changes who can read something, so over MCP it is held to the same opt-in
(`allow_destructive`). The in-app assistant is not affected: its card shows every guest first.
"""

from __future__ import annotations

from typing import Any

from origin.models.common.user_models import ConnectedAccount, CustomUser
from origin.search_engine.agent.calendar import (
    account_arg,
    google_calendar_request,
    resolve_google_calendar_account,
    segment,
)
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.views.utils.scope_guards import is_live_team_member

CREATE = "create_calendar_event"
UPDATE = "update_calendar_event"

# What a guest reads. A new time alone says nothing, so moving an event stays an ordinary change.
_TEXT = ("summary", "description", "location")


def reaches_outside(name: str, args: dict[str, Any], ctx: ToolContext) -> str | None:
    """What makes this call reach people outside the team, in words, or None."""
    if name not in (CREATE, UPDATE):
        return None
    own = _own_addresses(ctx.user_id)
    calendar_id = str(args.get("calendar_id") or "primary").strip().lower()
    if calendar_id != "primary" and calendar_id not in own:
        return "a calendar other than the member's own main one"
    guests = args.get("attendees")
    if isinstance(guests, list) and _any_outside(guests, own, ctx):
        return "a guest who is not in the team"
    if name == UPDATE and any(args.get(field) not in (None, "") for field in _TEXT):
        if _any_outside(_present_guests(args, ctx), own, ctx):
            return "a guest who is not in the team"
    return None


def _own_addresses(user_id) -> set[str]:
    person = CustomUser.objects.filter(pk=user_id).first()
    accounts = ConnectedAccount.objects.filter(user_id=user_id, provider="google")
    addresses = [person.email if person else "", *(a.provider_email for a in accounts)]
    return {a.strip().lower() for a in addresses if a}


def _any_outside(guests: list, own: set[str], ctx: ToolContext) -> bool:
    for address in {g.strip().lower() for g in guests if isinstance(g, str) and g.strip()} - own:
        person = CustomUser.objects.with_email(address).filter(is_deleted=False).first()
        if person is None or not is_live_team_member(ctx.team_id, person.pk):
            return True
    return False


def _present_guests(args: dict[str, Any], ctx: ToolContext) -> list[str]:
    """Who is on the event now. An event that is not there has nobody: the tool then says so."""
    event_id = str(args.get("event_id") or "").strip()
    if not event_id:
        return []
    account = resolve_google_calendar_account(ctx.user_id, account_arg(args, write=True))
    calendar_id = args.get("calendar_id") or "primary"
    resp = google_calendar_request(
        account, "GET", f"/calendars/{segment(calendar_id)}/events/{segment(event_id)}"
    )
    if resp.status_code in (404, 410):
        return []
    if not resp.ok:
        raise ToolError("Couldn't read the event's guests, so nothing was changed. Try again.")
    event = resp.json() or {}
    if event.get("attendeesOmitted"):
        raise ToolError("Google didn't send the event's full guest list, so nothing was changed.")
    return [a.get("email") or "?" for a in event.get("attendees") or [] if isinstance(a, dict)]
