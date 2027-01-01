"""Which AI product a connected app or API key is: `claude`, `chatgpt`, `cursor`, `windsurf` or none.

MIP-1568 (Claude, ChatGPT), MIP-4185 (Cursor, Windsurf, and the API key's name).

Ken wants the official Claude / ChatGPT icon on what those connections did. The family is a
coarse, closed label; it is stamped on a connected app's `via` when it writes
(`McpOAuthCredential.via`), and `via_for_viewer` decides who may read it.

**What is trusted.** Registration is open (`services/mcp_oauth.py`): anyone may register a client
under any name, so the NAME is never read here. Two paths, by how the client came to be:

* A client registered by DCR (its `client_id` is a random string; the registration cannot be
  edited afterwards, no registration access token is issued). The signal is its REGISTERED
  REDIRECT URIs, and all of them: the family is earned only when every registered redirect URI
  is an official callback of that one family, compared exactly (no parsing, so no parser
  differential: a lookalike host, a userinfo trick, a port, a query, a trailing slash, an
  upper-case host all fail the comparison). A client that lists its own address next to an
  official one earns nothing. Why this is enough: the authorization code is sent to the registered
  redirect URI, so a client that registers only the official callbacks sends it to claude.ai /
  chatgpt.com and cannot read it; it never gets a token, so no write carries its stamp.
* A client identified by a metadata document (CIMD: its `client_id` IS an https URL). Its row is
  rebuilt from the document, and refreshed when the document's cache expires, so a stranger could
  first connect with a callback of its own and later publish an official-only document: the
  redirect URIs of such a row prove nothing. The signal is the `client_id` URL itself, compared
  exactly with the official metadata documents: only the owner of claude.ai / chatgpt.com can
  serve a document there. A CIMD client under any other URL earns nothing, whatever it lists.

**What is assumed** (Genos docs `operations/MCP_OAUTH_CLIENTS.md`, probe logs 2026-11-07):

* claude.ai (web, Desktop, mobile, Cowork) uses one fixed callback,
  `https://claude.ai/api/mcp/auth_callback` (observed). `https://claude.com/api/mcp/auth_callback`
  is ASSUMED to be its twin on Anthropic's other domain: it is in no doc or log of this repo, and
  is listed only because the domain is Anthropic's to serve.
* claude.ai connects with the metadata document `https://claude.ai/oauth/mcp-oauth-client-metadata`
  (observed in production); ChatGPT's is `https://chatgpt.com/oauth/client.json`, or
  `https://chatgpt.com/oauth/{callback_id}/client.json` (documented in RESEARCH.md, not observed).
* ChatGPT uses `https://chatgpt.com/connector_platform_oauth_redirect` (observed), or, for a
  server that does not meet its issuer-identification rule, `https://chatgpt.com/connector/oauth/
  {callback_id}` (documented; the id's character set is not stated, so a conservative one is
  accepted). OpenAI's developer-console callback and `chat.openai.com` are not listed on purpose.

**Claude Code**, which runs on the member's own machine, cannot be proven that way; it is taken at
its word (Ken asked for its mark, 2026-12-08), inside limits:

* Connected by sign-in: a DCR client whose EVERY redirect URI is plain http to a loopback address
  and whose registered name is Claude Code's (`Claude Code`, or `Claude Code (<server>)`). A remote
  stranger cannot earn this: the code is delivered to the member's own machine.
* Called with an API key: the request's User-Agent is `claude-code/<version>`. Only a holder of the
  key can send it.

What that allows, knowingly: a program the member runs or hands a key to can call itself Claude
Code and put the Claude mark on that member's own writes. The mark is a label; nothing is granted
by it. A client with a web (https) redirect never earns a family from its name or its User-Agent.

**Cursor** signs in with its own https callback, and its desktop app adds one fixed loopback one
(cursor.com/docs/context/mcp, read 2027-01-01). A DCR client earns `cursor` when it registers the
https callback and nothing but those two: a stranger cannot receive a code sent to either.

**An API key** is also read by the name its owner gave it (MIP-4185): a script or an editor that
calls with a key says nothing else about itself. The name must hold exactly one of the four app
names as a word ("Cursor", "Claude scheduled job"). Only the member can name their key, and the mark
is on that member's own writes alone.

Not covered, so no icon: Windsurf by sign-in (no callback of its own is documented), other loopback
clients, and any other client.

**Marked and counted.** Every family here gets a mark. The agent lists, the counts and the stored
`app_family` columns still know only `claude` and `chatgpt` (`counted_family`).
"""

from __future__ import annotations

import re
from typing import Any

APP_FAMILIES: tuple[str, ...] = ("claude", "chatgpt", "cursor", "windsurf")
# The families the lists, counts and `app_family` columns tell apart; the others are "other".
COUNTED_FAMILIES: tuple[str, ...] = ("claude", "chatgpt")
# What a person calls it: short enough for the first line of a card on a phone (MIP-4120).
APP_NAMES: dict[str, str] = {
    "claude": "Claude",
    "chatgpt": "ChatGPT",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
}
# The `via` kinds that may carry a family.
APP_VIA_KINDS: tuple[str, ...] = ("oauth", "api_key")

# Per family: callbacks compared as whole strings, and patterns that must match the whole string.
_CALLBACKS: dict[str, tuple[frozenset[str], tuple[re.Pattern[str], ...]]] = {
    "claude": (
        frozenset(
            {
                "https://claude.ai/api/mcp/auth_callback",
                "https://claude.com/api/mcp/auth_callback",
            }
        ),
        (),
    ),
    "chatgpt": (
        frozenset({"https://chatgpt.com/connector_platform_oauth_redirect"}),
        (re.compile(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,128}"),),
    ),
}


_CURSOR_CALLBACK = "https://www.cursor.com/agents/mcp/oauth/callback"
_CURSOR_DESKTOP_CALLBACK = "http://localhost:8787/callback"


def _is_callback_of(family: str, uri: str) -> bool:
    exact, patterns = _CALLBACKS[family]
    return uri in exact or any(p.fullmatch(uri) for p in patterns)


# The official metadata documents (CIMD client ids), whole-string comparisons.
_METADATA_DOCUMENTS: dict[str, tuple[frozenset[str], tuple[re.Pattern[str], ...]]] = {
    "claude": (
        frozenset(
            {
                "https://claude.ai/oauth/mcp-oauth-client-metadata",
                # Claude Code's, used when a server offers CIMD. Its redirects are loopback, so it
                # is no stronger proof than the name rule below, only independent of the name.
                "https://claude.ai/oauth/claude-code-client-metadata",
            }
        ),
        (),
    ),
    "chatgpt": (
        frozenset({"https://chatgpt.com/oauth/client.json"}),
        (re.compile(r"https://chatgpt\.com/oauth/[A-Za-z0-9_-]{1,128}/client\.json"),),
    ),
}


def _is_metadata_document_of(family: str, client_id: str) -> bool:
    exact, patterns = _METADATA_DOCUMENTS[family]
    return client_id in exact or any(p.fullmatch(client_id) for p in patterns)


_LOOPBACK_REDIRECT = re.compile(r"http://(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?(/[^?#]*)?")
_CLAUDE_CODE_CLIENT_NAME = re.compile(r"Claude Code( \(.*\))?")
_CLAUDE_CODE_USER_AGENT = re.compile(r"claude-code/\d")


_KEY_NAME_WORDS = re.compile(r"(?<![a-z])(claude|chatgpt|cursor|windsurf)(?![a-z])")


def key_name_family(name: Any) -> str | None:
    """The app an API key's owner named it after: exactly one family as a word, else None."""
    if not isinstance(name, str):
        return None
    found = set(_KEY_NAME_WORDS.findall(name.lower()))
    return found.pop() if len(found) == 1 else None


def counted_family(family: str | None) -> str | None:
    """`family` when the lists and counts tell it apart (`claude`, `chatgpt`), else None."""
    return family if family in COUNTED_FAMILIES else None


def user_agent_family(user_agent: Any) -> str | None:
    """`claude` when a request says it is Claude Code, else None. Self-reported, so only read for a
    caller that holds the member's API key (see the module docstring)."""
    if isinstance(user_agent, str) and _CLAUDE_CODE_USER_AGENT.match(user_agent):
        return "claude"
    return None


def app_family(application: Any) -> str | None:
    """The family of an official client; otherwise None.

    A client whose `client_id` is a URL (CIMD) is judged by that URL alone; any other client by
    its registered redirect URIs (every one an official callback of one family). The client's name
    is read in one case only: every redirect is a loopback address and the name is Claude Code's."""
    client_id = getattr(application, "client_id", None)
    if isinstance(client_id, str) and client_id[:8].lower() == "https://":
        return next(
            (f for f in _METADATA_DOCUMENTS if _is_metadata_document_of(f, client_id)),
            None,
        )
    raw = getattr(application, "redirect_uris", None)
    if not isinstance(raw, str):
        return None
    uris = raw.split()
    if not uris:
        return None
    for family in _CALLBACKS:
        if all(_is_callback_of(family, uri) for uri in uris):
            return family
    if _CURSOR_CALLBACK in uris and set(uris) <= {_CURSOR_CALLBACK, _CURSOR_DESKTOP_CALLBACK}:
        return "cursor"
    name = getattr(application, "name", None)
    if (
        isinstance(name, str)
        and _CLAUDE_CODE_CLIENT_NAME.fullmatch(name)
        and all(_LOOPBACK_REDIRECT.fullmatch(uri) for uri in uris)
    ):
        return "claude"
    return None


def credential_family(credential: Any) -> str | None:
    """The family of `credential`, else None.

    What `McpOAuthCredential.via` / `ApiKey.via` stamped, read from the credential in hand; any
    other kind of credential, one that cannot say, and a family that is not one of `APP_FAMILIES`
    all answer None."""
    if getattr(credential, "kind", None) not in APP_VIA_KINDS:
        return None
    try:
        via = credential.via()
    except Exception:  # noqa: BLE001 - a credential that cannot describe itself has no family
        return None
    app = via.get("app") if isinstance(via, dict) else None
    return app if isinstance(app, str) and app in APP_FAMILIES else None
