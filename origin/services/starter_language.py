"""The one language of what Genos writes for a new person (MIP-4355): the starter project, the
to-dos and the Genos Guide. Japanese for Japanese, English for everyone else, as the starter texts
are written in these two only. What exists already is never rewritten or added to."""

from __future__ import annotations

from origin.services.start_here_note import resolve_locale


def starter_language(user, request=None, asked=None) -> str:
    """`ja` or `en`. `asked` is the language the app is showing, when it says so; else the
    account's own, else the browser's."""
    if isinstance(asked, str) and asked.strip():
        locale = asked.strip().lower().split("-")[0]
    else:
        locale = resolve_locale(user, request)
    return "ja" if locale == "ja" else "en"
