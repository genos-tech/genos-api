"""What a notification says about a message (MIP-4186).

A message's stored `body_text` covers text only, so one that is just a photo, a GIF, a video or
a file had no words. Those are read from the body's blocks and said in the reader's language.
"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

from origin.search_engine.text_extraction import extract_text
from origin.services.emoji_words import said_by_name

_MEDIA = ("image", "video", "audio", "file")
_NAME_MAX = 100

# One of a kind, several of it (after `{n}`), and what came when nothing tells its kind. The plural
# forms stand beside the number so that no language needs a plural rule.
_WORDS = {
    "en": {
        "image": ("Photo", "{n} photos"),
        "gif": ("GIF", "{n} GIFs"),
        "video": ("Video", "{n} videos"),
        "audio": ("Audio", "{n} audio files"),
        "file": ("File", "{n} files"),
        "any": "Attachment",
    },
    "ja": {
        "image": ("写真", "写真{n}枚"),
        "gif": ("GIF", "GIF {n}件"),
        "video": ("動画", "動画{n}本"),
        "audio": ("音声", "音声{n}件"),
        "file": ("ファイル", "ファイル{n}件"),
        "any": "添付ファイル",
    },
    "es": {
        "image": ("Foto", "{n} fotos"),
        "gif": ("GIF", "{n} GIF"),
        "video": ("Video", "{n} videos"),
        "audio": ("Audio", "{n} audios"),
        "file": ("Archivo", "{n} archivos"),
        "any": "Archivo adjunto",
    },
    "fr": {
        "image": ("Photo", "{n} photos"),
        "gif": ("GIF", "{n} GIF"),
        "video": ("Vidéo", "{n} vidéos"),
        "audio": ("Audio", "{n} fichiers audio"),
        "file": ("Fichier", "{n} fichiers"),
        "any": "Pièce jointe",
    },
    "zh": {
        "image": ("照片", "{n}张照片"),
        "gif": ("GIF", "{n}个GIF"),
        "video": ("视频", "{n}个视频"),
        "audio": ("音频", "{n}个音频"),
        "file": ("文件", "{n}个文件"),
        "any": "附件",
    },
    "hi": {
        "image": ("फ़ोटो", "{n} फ़ोटो"),
        "gif": ("GIF", "{n} GIF"),
        "video": ("वीडियो", "{n} वीडियो"),
        "audio": ("ऑडियो", "{n} ऑडियो"),
        "file": ("फ़ाइल", "{n} फ़ाइलें"),
        "any": "अटैचमेंट",
    },
    "ar": {
        "image": ("صورة", "صور: {n}"),
        "gif": ("صورة GIF", "صور GIF: {n}"),
        "video": ("فيديو", "مقاطع فيديو: {n}"),
        "audio": ("مقطع صوتي", "مقاطع صوتية: {n}"),
        "file": ("ملف", "ملفات: {n}"),
        "any": "مرفق",
    },
}
_LIST_COMMA = {"ja": "、", "zh": "、", "ar": "، "}
_FILE_NAMED = {"fr": "{word} : {name}", "ja": "{word}：{name}", "zh": "{word}：{name}"}


def _say(items: tuple, language: str | None) -> str:
    """`items`: `(kind, file name)` of what came. Empty: something of an unknown kind."""
    code = (language or "").strip().lower().split("-")[0]
    code = code if code in _WORDS else "en"
    words = _WORDS[code]
    if not items:
        return words["any"]
    if len(items) == 1:
        kind, name = items[0]
        word = words[kind][0]
        if kind != "file" or not name:
            return word
        return _FILE_NAMED.get(code, "{word}: {name}").format(word=word, name=name)
    counts: dict[str, int] = {}
    for kind, _ in items:
        counts[kind] = counts.get(kind, 0) + 1
    # One of a kind beside others is said by its word alone: "2 photos, Video".
    return _LIST_COMMA.get(code, ", ").join(
        words[kind][1].format(n=n) if n > 1 else words[kind][0] for kind, n in counts.items()
    )


class Said(str):
    """The words for what came with a message: a string (in English until asked otherwise) that
    can be said again in the language of each reader."""

    items: tuple

    def __new__(cls, items: tuple, language: str | None = None):
        said = super().__new__(cls, _say(items, language))
        said.items = items
        return said

    def in_language(self, language: str | None) -> Said:
        return Said(self.items, language)


def _blocks(body):
    """Every block of a body, nested ones too, in reading order."""
    stack = list(reversed(body)) if isinstance(body, list) else []
    while stack:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        yield block
        children = block.get("children")
        if isinstance(children, list):
            stack.extend(reversed(children))


def _path_of(url: str) -> str:
    """The path of a file's address. The sender's client wrote it: one that cannot be read is no
    reason to lose the notification."""
    try:
        return urlsplit(url).path
    except ValueError:
        return ""


def _media(body) -> list[tuple[str, str]]:
    found = []
    for block in _blocks(body):
        kind = block.get("type")
        props = block.get("props")
        if kind not in _MEDIA or not isinstance(props, dict):
            continue
        url, name = props.get("url"), props.get("name")
        url = url if isinstance(url, str) else ""
        name = name.strip() if isinstance(name, str) else ""
        # A block with neither is an empty placeholder: nothing was sent in it.
        if not url and not name:
            continue
        path = _path_of(url)
        if kind == "image" and path.lower().endswith(".gif"):
            kind = "gif"
        name = name or unquote(path.rsplit("/", 1)[-1])
        found.append((kind, name[:_NAME_MAX] if kind == "file" else ""))
    return found


def _with_task_ids(node, depth: int = 0):
    """A `#` task chip read as its display id: its stored title is not the sender's words."""
    if depth > 40:
        return None
    if isinstance(node, list):
        return [_with_task_ids(n, depth + 1) for n in node]
    if not isinstance(node, dict):
        return node
    if node.get("type") == "hashTask":
        props = node.get("props") if isinstance(node.get("props"), dict) else {}
        return {"type": "text", "text": f"#{props.get('displayId') or 'task'}"}
    return {key: _with_task_ids(value, depth + 1) for key, value in node.items()}


def _text(body) -> str:
    return " ".join(extract_text(_with_task_ids(body)).split())


def _is_blank(body) -> bool:
    """Only empty lines: what a composer sends with files it uploads after the message."""
    return (
        isinstance(body, list)
        and bool(body)
        and all(
            isinstance(block, dict)
            and block.get("type") == "paragraph"
            and not block.get("content")
            and not block.get("children")
            for block in body
        )
    )


def _kind_of_mime(mime: str) -> str:
    if mime == "image/gif":
        return "gif"
    family = mime.split("/", 1)[0]
    return family if family in _MEDIA else "file"


def _attached(message) -> tuple:
    rows = getattr(message, "attachments", None)
    if rows is None:
        return ()
    items = []
    for row in rows.all():
        kind = _kind_of_mime(row.mime or "")
        items.append((kind, (row.original_name or "")[:_NAME_MAX] if kind == "file" else ""))
    return tuple(items)


def words_of(message, *, by_name: bool = True) -> str:
    """The text of a message, or `Said` what came with it when it has none. Not cut.

    `by_name`: a team's picture emoji by its name, for where only text can be shown."""
    body = getattr(message, "body", None)
    stored = getattr(message, "body_text", "") or ""
    media = _media(body)
    if media:
        # Not the stored line: a client that begins with the file writes the file's label there,
        # in the sender's language, and leaves out the text below it.
        text = _text(body)
        if not text:
            return Said(tuple(media))
    elif stored.strip():
        text = stored
    else:
        # The stored line is the first block's alone: the text may stand lower.
        text = _text(body) if body else ""
        if not text:
            return Said(_attached(message)) if _is_blank(body) else ""
    return said_by_name(text, body) if by_name else text
