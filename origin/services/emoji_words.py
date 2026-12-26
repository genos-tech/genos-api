"""A team's picture emoji where only text can be shown, such as a phone's notification.

The stored text of a message keeps the code, ":done2:", which the apps draw as the picture.
A notification has no pictures, so there it is said by its name.
"""

import re

_CODE = re.compile(r":([a-z0-9_+-]{1,50}):")


def _names(node, found: set[str]) -> set[str]:
    """The picture emoji a BlockNote body holds, wherever they stand in it."""
    if isinstance(node, list):
        for child in node:
            _names(child, found)
    elif isinstance(node, dict):
        if node.get("type") == "customEmoji":
            name = (node.get("props") or {}).get("name")
            if isinstance(name, str):
                found.add(name)
        for child in node.values():
            if isinstance(child, (list, dict)):
                _names(child, found)
    return found


def said_by_name(text: str, body) -> str:
    """`text` with the codes of the emoji in `body` replaced by their names. Anything else that
    looks like a code, such as a part of a time, stays as it was written."""
    if ":" not in (text or ""):
        return text or ""
    names = _names(body, set())
    return _CODE.sub(lambda m: m[1] if m[1] in names else m[0], text) if names else text


def reaction_by_name(emoji: str) -> str:
    """A reaction is one emoji: a character, or a team's ":name:"."""
    found = _CODE.fullmatch(emoji or "")
    return found[1] if found else emoji or ""
