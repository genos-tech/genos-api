"""The notice that tells a person their join or note access request was answered.

Written with the answer, in the same transaction, so it exists however the request was answered.
The sentences are the ones genos-sockets files with `POST /inbox/`, which keeps one notice of
the same words (MIP-3617).
"""

from __future__ import annotations

from origin.models.common.inbox_models import InboxItems
from origin.services import block_effects, inbox_via
from origin.views.utils.inbox_approval import (
    JOIN_GM_REQUEST,
    JOIN_PROJECT_REQUEST,
    JOIN_TEAM_REQUEST,
    NOTE_ACCESS_REQUEST,
)

# Followed by the name of what the requester may now open.
_APPROVED = {
    JOIN_TEAM_REQUEST: "Request has been approved to join the team: ",
    JOIN_PROJECT_REQUEST: "Request has been approved to join the project: ",
    JOIN_GM_REQUEST: "Request has been approved to join the GM: ",
    NOTE_ACCESS_REQUEST: "Your request was approved — you can now view the note: ",
}
# The title of the approval's push and email: the one that is sent (MIP-3651).
_APPROVED_TITLE = {
    JOIN_TEAM_REQUEST: "Your request to join {name} was approved",
    JOIN_PROJECT_REQUEST: "Your request to join {name} was approved",
    JOIN_GM_REQUEST: "Your request to join {name} was approved",
    NOTE_ACCESS_REQUEST: "Your request to access {name} was approved",
}
_REJECTED = {
    JOIN_TEAM_REQUEST: "Request has been rejected to join the team.",
    JOIN_PROJECT_REQUEST: "Request has been rejected to join the project.",
    JOIN_GM_REQUEST: "Request has been rejected to join the GM.",
    NOTE_ACCESS_REQUEST: "Your request to access the note has been declined.",
}


def _paragraph(*runs: dict) -> dict:
    return {
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": list(runs),
        "children": [],
    }


def _write(
    item: InboxItems, answered_by, first: dict, optionals: dict | None, title: str | None = None
) -> None:
    from origin.services.webpush_dispatch import schedule_push_for_inbox_item

    if item.sender_id is None:
        return
    notice = InboxItems.objects.create(
        team_id=item.team_id,
        sender=answered_by,
        receiver_id=item.sender_id,
        item_body=[first, _paragraph()],
        item_type=0,
        # A connected app's write also says which app (kind + official family only, MIP-1569),
        # for the requester's card to draw its icon; anyone else's write adds nothing.
        item_optionals=block_effects.as_answer(inbox_via.stamped(optionals)),
        is_read=False,
    )
    schedule_push_for_inbox_item(notice, title=title)


def tell_approved(item: InboxItems, answered_by, name: str, optionals: dict | None = None) -> None:
    """`optionals` is what the requester's card links to, which they may open now."""
    lead = {"text": _APPROVED[item.item_type], "type": "text", "styles": {}}
    named = {"text": name, "type": "text", "styles": {"bold": True, "textColor": "pink"}}
    # One line, and short: it is an email subject too.
    title = _APPROVED_TITLE[item.item_type].format(name=" ".join(name.split())[:200])
    _write(item, answered_by, _paragraph(lead, named), optionals, title)


def tell_rejected(item: InboxItems, answered_by) -> None:
    """No link: it would name something the requester may not open."""
    text = {"text": _REJECTED[item.item_type], "type": "text", "styles": {"textColor": "red"}}
    _write(item, answered_by, _paragraph(text), None)
