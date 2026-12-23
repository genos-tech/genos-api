"""Everything Genos says to LiveKit, the media server of huddles, and hears from it (MIP-3530).

Three small things, so no LiveKit package: a join token (a JWT signed with the API secret), one HTTP
call (`CreateRoom`) and the check of a webhook's signature. The official package is asynchronous and
brings protobuf and aiohttp; this API serves requests on synchronous threads.

Only what every LiveKit server has is used, so our own server works by changing three settings:
`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`.

What LiveKit is told: a room name (`huddle-<uuid>`) and a random participant id. Never a name, an
email, a user id, a chat or a team. Tokens and secrets are never logged.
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
# (connect, read). A person waits for this call, and a server thread with them.
TIMEOUT_SECONDS = (2, 3)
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
    """A token that opens `room` for `identity`, to talk, show and listen, and nothing else."""
    return _sign(
        {
            "sub": identity,
            "video": {
                "roomJoin": True,
                "room": room,
                "canSubscribe": True,
                "canPublish": True,
                "canPublishSources": ["microphone", "camera", "screen_share"],
                "canPublishData": False,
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


def create_room(room: str) -> str:
    """Make `room` with our limits, or find the one that is open: LiveKit answers the same for both.
    Returns the room's sid. Raises `LiveKitUnavailable`."""
    try:
        answer = requests.post(
            f"{_http_url()}/twirp/livekit.RoomService/CreateRoom",
            json={
                "name": room,
                "empty_timeout": EMPTY_ROOM_SECONDS,
                "departure_timeout": DEPARTURE_SECONDS,
                "max_participants": MAX_PARTICIPANTS,
            },
            headers={
                "Authorization": f"Bearer {_sign({'video': {'roomCreate': True}}, seconds=60)}"
            },
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning("LiveKit CreateRoom failed room=%s: %s", room, type(exc).__name__)
        raise LiveKitUnavailable from None
    try:
        sid = answer.json()["sid"] if answer.status_code == 200 else None
    except (ValueError, KeyError, TypeError):
        sid = None
    if not isinstance(sid, str) or not sid:
        logger.warning("LiveKit CreateRoom refused room=%s status=%s", room, answer.status_code)
        raise LiveKitUnavailable
    return sid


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
