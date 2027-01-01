"""`POST /api/v3/notes/markdown/` (MIP-4188): Markdown to note blocks, and blocks to Markdown.

For a client that has no editor of its own (the phone app): it imports a Markdown file as a note and
shares a note as Markdown. A pure conversion: nothing is read from the database and nothing is
stored. The note is then created or read through the note routes, under their own access rules.

Mentions and `#` references stay plain text: an imported file is not a message to the people it
names.
"""

import json

from rest_framework import status
from rest_framework.response import Response

from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.search_engine.agent.tools.body_limits import max_body_bytes
from origin.services.throttles import WindowRateThrottle
from origin.views.common.base_auth_api_view import AuthenticatedAPIView

#: A stored note is larger as blocks than as text.
MAX_BLOCKS_BYTES = 512 * 1024
#: Every row of a table is written as wide as its widest one, so the cells written out can be far
#: more than the cells sent.
MAX_TABLE_CELLS = 20_000


class NoteMarkdownThrottle(WindowRateThrottle):
    scope = "note_markdown"
    rate = "20/min"
    fail_closed = True


def _size(text: str) -> int:
    # `surrogatepass`: JSON can carry a lone surrogate, which a strict encode refuses.
    return len(text.encode("utf-8", errors="surrogatepass"))


def _table_cells(blocks: list) -> int:
    """The cells all tables would be written out with. Without recursion: the depth is a client's."""
    total, left = 0, [blocks]
    while left:
        node = left.pop()
        if isinstance(node, dict):
            rows = node.get("rows")
            if isinstance(rows, list):
                widths = [
                    len(row["cells"])
                    for row in rows
                    if isinstance(row, dict) and isinstance(row.get("cells"), list)
                ]
                total += len(widths) * max(widths, default=0)
            left.extend(node.values())
        elif isinstance(node, list):
            left.extend(node)
    return total


def _refused(message: str, code: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response({"error": message}, status=code)


class NoteMarkdownView(AuthenticatedAPIView):
    """Body: `{"markdown": str}` answers `{"blocks": [...]}`; `{"blocks": [...]}` answers
    `{"markdown": str}`. 413 past the size limit."""

    throttle_classes = [NoteMarkdownThrottle]

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        markdown, blocks = data.get("markdown"), data.get("blocks")
        too_large = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        if isinstance(markdown, str) and blocks is None:
            if _size(markdown) > max_body_bytes():
                return _refused("The text is too large.", too_large)
            # A BOM or Windows line ends would hide a heading on the first line.
            text = markdown.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
            return Response({"blocks": markdown_to_blocks(text)})
        if isinstance(blocks, list) and markdown is None:
            if (
                _size(json.dumps(blocks, ensure_ascii=False)) > MAX_BLOCKS_BYTES
                or _table_cells(blocks) > MAX_TABLE_CELLS
            ):
                return _refused("The note is too large.", too_large)
            return Response({"markdown": blocks_to_markdown(blocks)})
        return _refused("Send `markdown` (text) or `blocks` (a list).")
