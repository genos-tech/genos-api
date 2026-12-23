"""An app's markdown as the chat message a draft holds: text, lists, links and mentions of people.

Anything else is refused in a sentence that says what to change. A link always shows its full
address, because the member reads the draft before sending it.
"""

from __future__ import annotations

from typing import Any

from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.entity_chips import resolve_chip

TEXT_BLOCKS = frozenset({"paragraph", "bulletListItem", "numberedListItem", "checkListItem"})
_ITEMS = ("task:", "milestone:", "project:", "note:", "chat:", "todo:")

ONLY_THIS = (
    "A chat draft holds text, lists, links and mentions of people only. Remove headings, tables, "
    "quotes, code blocks, divider lines and formulas, and write it as plain sentences or lists."
)
NO_IMAGES = (
    "A chat draft holds no images or files. Remove the image, or write its web address as a link."
)
NO_GROUPS = (
    "A chat draft cannot mention a group. Mention people one by one, "
    "or write the group's name as plain text."
)
NO_GROUP = "A mentioned group was not found. Write the group's name as plain text."
NO_REFERENCES = (
    "A chat draft cannot hold a reference to a Genos item or a path. "
    "Write the full web address (https://...) instead."
)
BAD_ADDRESS = (
    "A link's address holds a space or a hidden character. Write the address alone, "
    "with those percent-encoded."
)
NO_PERSON = (
    "A mentioned person was not found. Take the user id from `get_team_members`, "
    "or write the name as plain text."
)


def _refuse_reference(token: str) -> None:
    raise ToolError(NO_REFERENCES)


def message_blocks(
    markdown: str, ctx: ToolContext, *, groups: bool = False
) -> list[dict[str, Any]]:
    """The blocks of the message, or `ToolError` saying what to change.

    `groups=True` lets it mention a group: for the assistant's own message, whose card shows the
    person how many are told (MIP-3518)."""

    def chips(token: str) -> dict[str, Any] | None:
        if token.startswith("group:"):
            if not groups:
                raise ToolError(NO_GROUPS)
            chip = resolve_chip(token, team_id=ctx.team_id, user_id=ctx.user_id)
            if chip is None:
                raise ToolError(NO_GROUP)
            return chip
        if token.startswith("user:"):
            chip = resolve_chip(token, team_id=ctx.team_id, user_id=ctx.user_id)
            if chip is None:
                raise ToolError(NO_PERSON)
            return chip
        if token.startswith(_ITEMS):
            raise ToolError(NO_REFERENCES)
        # A web address, or a bare `#PRJ-1`, which stays the words that were typed.
        return None

    blocks = markdown_to_blocks(
        markdown,
        entity_link_resolver=_refuse_reference,
        entity_chip_resolver=chips,
        line_breaks=True,
    )
    _check(blocks)
    return blocks


def _check(blocks: list[dict[str, Any]]) -> None:
    for block in blocks:
        if block["type"] not in TEXT_BLOCKS:
            raise ToolError(ONLY_THIS)
        block["content"] = _inline(block.get("content") or [])
        _check(block.get("children") or [])


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "styles": {}}


def _inline(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for node in nodes:
        if node["type"] in ("text", "mention", "mentionGroup"):
            out.append(node)
            continue
        if node["type"] != "link":
            raise ToolError(ONLY_THIS)
        href = node["href"]
        label = "".join(part.get("text", "") for part in node["content"])
        before = out[-1].get("text", "") if out else ""
        if before.endswith("!") or "![" in label:
            raise ToolError(NO_IMAGES)
        if not href.isprintable() or " " in href:
            raise ToolError(BAD_ADDRESS)
        if label.strip() in (href, href.removeprefix("mailto:"), ""):
            out.append({**node, "content": node["content"] or [_text(href)]})
        else:
            shown = {"type": "link", "href": href, "content": [_text(href)]}
            out.extend([_text(f"{label} ("), shown, _text(")")])
    return out
