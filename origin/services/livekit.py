"""Everything Genos says to LiveKit, the media server of huddles, and hears from it (MIP-3530).

Three small things, so no LiveKit package: a join token (a JWT signed with the API secret), five
small HTTP calls and the check of a webhook's signature. The official package is asynchronous and
brings protobuf and aiohttp; this API serves requests on synchronous threads.

Only what every LiveKit server has is used, so our own server works by changing three settings:
`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`.

What LiveKit is told: a room name (`huddle-<uuid>`) and a random participant id. Never a name, an
email, a user id, a chat or a team. Tokens and secrets are never logged. People in a call send each
other reactions and raised hands through it, which are not stored.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time

import jwt
import requests
from django.conf import settings

logger = logging.getLogger(__name__)

MAX_PARTICIPANTS = 25
# How long a token opens the door. A person who is in stays in: LiveKit renews theirs.
TOKEN_SECONDS = 600
# A room nobody came to closes after as long as a token for it could still be used.
EMPTY_ROOM_SECONDS = TOKEN_SECONDS
# After the last person left: long enough for a page reload or a lost connection to come back.
DEPARTURE_SECONDS = 30
# LiveKit bills every connection for at least this long, and in whole seconds, rounded up
# (https://docs.livekit.io/deploy/admin/billing). `huddles` counts the same way.
LEAST_SECONDS = 10
# More connections of one person in a minute than this, and they are out until the minute is over.
# Every reload, every other tab or device and every repaired line is one. Our own app cannot reach
# it: it asks for a token each time it joins again, which `HuddleJoinThrottle` allows 20 times a
# minute, and it waits when that is used up.
MAX_CONNECTIONS_A_MINUTE = 30
# (connect, read). A person waits for this call, and a server thread with them.
TIMEOUT_SECONDS = (2, 3)
# After LiveKit gave no answer at all, joins are refused at once for this long instead of each keeping
# a server thread waiting. Then one of them asks again.
QUIET_SECONDS = 5.0
_quiet_until = 0.0  # of this process
# Clocks of two servers differ a little.
CLOCK_SKEW_SECONDS = 60


class LiveKitUnavailable(Exception):
    """LiveKit gave no usable answer. The reason is in the log, never in the message."""


def _sign(claims: dict, *, seconds: int) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": settings.LIVEKIT_API_KEY,
            "iat": now,
            "nbf": now - 10,
            "exp": now + seconds,
            **claims,
        },
        settings.LIVEKIT_API_SECRET,
        algorithm="HS256",
    )


def join_token(room: str, identity: str) -> str:
    """A token that opens `room` for `identity`, to talk, show and listen, and to send the others
    in the call short data messages (reactions, a raised hand), which are not stored. Nothing else."""
    return _sign(
        {
            "sub": identity,
            "video": {
                "roomJoin": True,
                "room": room,
                "canSubscribe": True,
                "canPublish": True,
                "canPublishSources": ["microphone", "camera", "screen_share"],
                "canPublishData": True,  # reactions and raised hands
                "canUpdateOwnMetadata": False,
            },
            # LiveKit makes a room again when a token is used after it closed. Same limits then.
            "roomConfig": {
                "maxParticipants": MAX_PARTICIPANTS,
                "emptyTimeout": EMPTY_ROOM_SECONDS,
                "departureTimeout": DEPARTURE_SECONDS,
            },
        },
        seconds=TOKEN_SECONDS,
    )


def _http_url() -> str:
    """`LIVEKIT_URL` is the address the browser opens (`wss://`); the API is on the same host."""
    url = settings.LIVEKIT_URL.rstrip("/")
    for socket, web in (("wss://", "https://"), ("ws://", "http://")):
        if url.startswith(socket):
            return web + url[len(socket) :]
    return url


def _call(method: str, room: str, grant: dict, body: dict) -> dict | None:
    """One call to LiveKit's room API. None when LiveKit says that the room or the person is not
    there. Raises `LiveKitUnavailable` for anything else than a usable answer."""
    global _quiet_until
    try:
        answer = requests.post(
            f"{_http_url()}/twirp/livekit.RoomService/{method}",
            json=body,
            headers={"Authorization": f"Bearer {_sign({'video': grant}, seconds=60)}"},
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        _quiet_until = time.monotonic() + QUIET_SECONDS
        logger.warning("LiveKit %s failed room=%s: %s", method, room, type(exc).__name__)
        raise LiveKitUnavailable from None
    _quiet_until = 0.0
    try:
        said = answer.json()
    except ValueError:
        said = None
    if isinstance(said, dict):
        if answer.status_code == 200:
            return said
        # Not every 404: a wrong address answers one too.
        if answer.status_code == 404 and said.get("code") == "not_found":
            return None
    logger.warning("LiveKit %s refused room=%s status=%s", method, room, answer.status_code)
    raise LiveKitUnavailable


def create_room(room: str) -> str:
    """Make `room` with our limits, or find the one that is open: LiveKit answers the same for both.
    Returns the room's sid. Raises `LiveKitUnavailable`, at once when LiveKit did not answer a moment
    ago: a person waits for this one."""
    global _quiet_until
    if _quiet_until:
        now = time.monotonic()
        if now < _quiet_until:
            raise LiveKitUnavailable
        _quiet_until = now + QUIET_SECONDS  # for the others, until this one has its answer
    said = _call(
        "CreateRoom",
        room,
        {"roomCreate": True},
        {
            "name": room,
            "empty_timeout": EMPTY_ROOM_SECONDS,
            "departure_timeout": DEPARTURE_SECONDS,
            "max_participants": MAX_PARTICIPANTS,
        },
    )
    sid = (said or {}).get("sid")
    if not isinstance(sid, str) or not sid:
        logger.warning("LiveKit CreateRoom gave no room=%s", room)
        raise LiveKitUnavailable
    return sid


def remove_participant(room: str, identity: str) -> None:
    """Take one person out of a call; their app is told "removed". Fine when they are not in it.

    `revoke_token_ts` ends the tokens they hold, on LiveKit Cloud only. Our own server ignores it,
    so nothing relies on it: `huddles` never lets the same identity in again."""
    _call(
        "RemoveParticipant",
        room,
        {"roomAdmin": True, "room": room},
        {"room": room, "identity": identity, "revoke_token_ts": int(time.time())},
    )


def delete_room(room: str) -> None:
    """End a call for everybody in it; their apps are told "the room was deleted". Fine when it is
    not open. A token still valid opens it again: `huddles` then closes it again."""
    _call("DeleteRoom", room, {"roomCreate": True}, {"room": room})


def _list(method: str, room: str, grant: dict, body: dict, name: str) -> list[dict]:
    said = _call(method, room, grant, body)
    rows = [] if said is None else said.get(name)
    if not isinstance(rows, list):  # never taken for "nobody is there"
        logger.warning("LiveKit %s gave no list room=%s", method, room)
        raise LiveKitUnavailable
    return [row for row in rows if isinstance(row, dict)]


def list_rooms() -> list[dict]:
    """The rooms that are open (`name`, `sid`)."""
    return _list("ListRooms", "*", {"roomList": True}, {}, "rooms")


def list_participants(room: str) -> list[dict]:
    """Who is in `room` (`identity`, `sid`, `state`, `joined_at_ms`). Empty when it is not open."""
    grant = {"roomAdmin": True, "room": room}
    return _list("ListParticipants", room, grant, {"room": room}, "participants")


def verify_webhook(raw_body: bytes, authorization: str) -> bool:
    """True when LiveKit signed exactly these bytes: `Authorization` is a JWT signed with our API
    secret whose `sha256` claim is the hash of the body."""
    if not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET or not authorization:
        return False
    try:
        claims = jwt.decode(
            authorization,
            settings.LIVEKIT_API_SECRET,
            algorithms=["HS256"],
            issuer=settings.LIVEKIT_API_KEY,
            leeway=CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "iss", "sha256"]},
        )
    except (jwt.PyJWTError, ValueError):
        return False
    digest = base64.b64encode(hashlib.sha256(raw_body).digest())
    return hmac.compare_digest(digest, str(claims["sha256"]).encode("utf-8", "replace"))
