"""Do two BlockNote bodies read the same? (MIP-2806)

The editor never gives back the JSON a tool stored: it assigns block ids, fills in default props
(`isToggleable`, table cell props, `columnWidths`) and keeps an empty line at the end. Comparing the
raw documents therefore reported a "Description edited" for a body nobody had changed.

`same_readable_body` ignores exactly those things. Text, block types and order, nesting, checks,
levels, formatting, colours, link targets, chip targets, images and table cells all still count.
Anything this does not recognise is compared as it is, so the doubtful case is "changed".
"""

from __future__ import annotations

from typing import Any

#: Prop values that mean the same as the prop being absent.
_DEFAULT_PROPS = {
    "textColor": "default",
    "backgroundColor": "default",
    "textAlignment": "left",
    "isToggleable": False,
    "checked": False,
    "colspan": 1,
    "rowspan": 1,
}
#: Defaults that only hold for one block type.
_DEFAULT_PROPS_BY_TYPE = {
    "heading": {"level": 1},
    "codeBlock": {"language": "javascript"},
    "image": {"showPreview": True},
}


def _props(props: Any, kind: Any) -> dict:
    if not isinstance(props, dict):
        return {}
    defaults = {**_DEFAULT_PROPS, **_DEFAULT_PROPS_BY_TYPE.get(kind, {})}
    # `type(...)` too, so `0` never passes for `False`.
    return {
        key: value
        for key, value in props.items()
        if value is not None
        and value != ""
        and not (key in defaults and type(value) is type(defaults[key]) and value == defaults[key])
    }


def _inline(content: Any) -> list:
    """Inline content, with neighbouring runs of the same style joined and empty ones dropped."""
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return [] if content is None else [content]
    out: list = []
    for item in content:
        if isinstance(item, str):
            item = {"type": "text", "text": item}
        if not isinstance(item, dict):
            out.append(item)
            continue
        if item.get("type") == "text":
            text = item.get("text") or ""
            if not text:
                continue
            styles = {k: v for k, v in (item.get("styles") or {}).items() if v not in (None, False)}
            if out and isinstance(out[-1], dict) and out[-1].get("type") == "text":
                if out[-1]["styles"] == styles:
                    out[-1]["text"] += text
                    continue
            out.append({"type": "text", "text": text, "styles": styles})
        elif item.get("type") == "link":
            out.append({**item, "content": _inline(item.get("content"))})
        else:
            # A chip or another inline element: its props are what it points at.
            chip = {k: v for k, v in item.items() if k not in ("props", "content")}
            chip["props"] = _props(item.get("props"), item.get("type"))
            chip["content"] = _inline(item.get("content"))
            out.append(chip)
    return out


def _cell(cell: Any) -> dict:
    if isinstance(cell, dict) and cell.get("type") == "tableCell":
        return {
            "props": _props(cell.get("props"), "tableCell"),
            "content": _inline(cell.get("content")),
        }
    return {"props": {}, "content": _inline(cell)}


def _table(content: dict) -> dict:
    out = {k: v for k, v in content.items() if k not in ("rows", "columnWidths") and v is not None}
    widths = content.get("columnWidths")
    if isinstance(widths, list) and any(w is not None for w in widths):
        out["columnWidths"] = widths
    out["rows"] = [
        [_cell(c) for c in (row.get("cells") or [])] if isinstance(row, dict) else row
        for row in content.get("rows") or []
    ]
    return out


def _block(block: Any) -> Any:
    if not isinstance(block, dict):
        return block
    kind = block.get("type") or "paragraph"
    out = {
        k: v for k, v in block.items() if k not in ("id", "type", "props", "content", "children")
    }
    out["type"] = kind
    out["props"] = _props(block.get("props"), kind)
    content = block.get("content")
    if isinstance(content, dict) and content.get("type") == "tableContent":
        out["content"] = _table(content)
    else:
        out["content"] = _inline(content)
    out["children"] = [_block(child) for child in block.get("children") or []]
    return out


_EMPTY_LINE = {"type": "paragraph", "props": {}, "content": [], "children": []}


def _document(body: Any) -> Any:
    if body is None:
        return []
    if not isinstance(body, list):
        return body
    blocks = [_block(b) for b in body]
    while blocks and blocks[-1] == _EMPTY_LINE:
        blocks.pop()
    return blocks


def same_readable_body(old: Any, new: Any) -> bool:
    """True when `new` is `old` as an editor would write it back: nothing a reader sees differs."""
    return old == new or _document(old) == _document(new)
