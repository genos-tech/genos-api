"""What Apple is handed for one notification to one iPhone (MIP-3487).

Apple reads an APNs payload, so who wrote, where and how the message begins are sealed with the
phone's own key and opened on the phone by the app's notification service extension (genos-mobile,
`modules/genos-push/`). What Apple can read: a fixed sentence, the number for the app's icon, and
two digests that group and replace notifications. That sentence is also all a phone shows when it
cannot open the seal. The sealed text is never in a place where a phone would show it.

The words themselves come from `webpush_dispatch`, the one place that writes a notification.

The format, the same as `PushSeal.swift` in genos-mobile (its test opens a sample made here):
`genos.sealed` = base64(12-byte nonce, AES-256-GCM ciphertext, 16-byte tag), additional data
`genos.push.v1`, plain text the UTF-8 JSON `{title, subtitle, body, url, category}`, and,
only when they apply: `team`, the id of the team it is about, for a person who is on several
(MIP-3903); and what the phone picks the notification's picture by (MIP-4010): `who` (the id of
the person who did it), `app` (an AI app's family, such as `claude`) and `direct` (1: something written to
people, which an iPhone may show as a communication notification); and `reply`, for what can be
answered inside the notification (`push_replies.offer`, MIP-4040). One whose answer is a task
comment is under `commentReply` instead (MIP-4049): an app from before would take a `reply`
without a chat for a payload it cannot read. They are sealed like the words, and an app from
before a field passes over it.

A call for the phone's own call screen (`compose_ring`, MIP-4046) is sealed the same way, with the
additional data `genos.ring.v1`: `{name, chat, huddle, channel, url, pass}`. Apple reads nothing
of it but that it is a call.
"""

import base64
import hashlib
import json
import os
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = 1
CONTEXT = b"genos.push.v1"
RING_CONTEXT = b"genos.ring.v1"
# Shown when the phone cannot open the seal, in the app's languages.
FALLBACK_BODY = {
    "en": "You have a new notification",
    "ja": "新しい通知があります",
    "es": "Tienes una notificación nueva",
    "fr": "Vous avez une nouvelle notification",
    "zh": "您有一条新通知",
    "hi": "आपके लिए एक नई सूचना है",
    "ar": "لديك إشعار جديد",
}
FALLBACK_TITLE = "Genos"
# Apple refuses a payload over 4096 bytes. These keep the longest one well under it.
_TITLE_MAX = 120
_BODY_MAX = 180
_URL_MAX = 300
# What an address ends with and its group does not: the comment of a task
# (`activity_minimal_card.notice_links`), the item of the Inbox.
_ONE_OF_A_PLACE = re.compile(r"/comment/\d+$|(?<=^/workspace/inbox)/.*$")


def digest(value) -> str:
    """32 characters that stand for `value` and tell Apple nothing about it."""
    return base64.urlsafe_b64encode(hashlib.sha256(str(value).encode()).digest()[:24]).decode()


def _cut(text, most: int) -> str:
    # A control character is six bytes in the JSON and shows nothing: without them the longest
    # payload stays under Apple's limit.
    text = "".join(c if c >= " " or c == "\n" else " " for c in str(text or ""))
    return text if len(text) <= most else text[: most - 1].rstrip() + "…"


def seal(
    key_b64: str, content: dict, *, nonce: bytes | None = None, context: bytes = CONTEXT
) -> str:
    """`content` sealed with the phone's key. `nonce`: for a test's fixed sample only."""
    nonce = nonce or os.urandom(12)
    plain = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()
    sealed = AESGCM(base64.b64decode(key_b64)).encrypt(nonce, plain, context)
    return base64.b64encode(nonce + sealed).decode()


def compose(
    *,
    key_b64: str,
    language: str,
    title: str,
    subtitle: str,
    body: str,
    url: str,
    category: str,
    tag: str,
    badge: int | None,
    who: str = "",
    app: str | None = None,
    direct: bool = False,
    team_id=None,
    silent: bool = False,
    unseen: bool = False,
    reply: dict | None = None,
) -> tuple[bytes, str]:
    """`(payload, apns-collapse-id)`. A notification with the same `tag` replaces the one before,
    as on the web; those of one address are grouped, all comments of one task too. `who`, `app` and
    `direct`: see above.
    `silent`: it is shown without a sound. `unseen`: it goes to the list of notifications and nowhere
    else, for what the phone shows in another way already."""
    content = {
        "title": _cut(title, _TITLE_MAX),
        "subtitle": _cut(subtitle, _TITLE_MAX),
        "body": _cut(body, _BODY_MAX),
        "url": url if len(url or "") <= _URL_MAX else "",
        "category": category,
        **({"who": who} if who else {}),
        **({"app": app} if app else {}),
        **({"direct": 1} if direct else {}),
        **({"team": str(team_id)} if team_id else {}),
        **({("commentReply" if "task" in reply else "reply"): reply} if reply else {}),
    }
    aps = {
        "alert": {
            "title": FALLBACK_TITLE,
            "body": FALLBACK_BODY.get(language, FALLBACK_BODY["en"]),
        },
        # Lets the app's extension open the seal and write the words before they are shown.
        "mutable-content": 1,
        **({} if silent or unseen else {"sound": "default"}),
        **({"interruption-level": "passive"} if unseen else {}),
        "thread-id": digest(_ONE_OF_A_PLACE.sub("", url or "")),
        **({"badge": badge} if badge is not None else {}),
    }
    payload = {"aps": aps, "genos": {"v": VERSION, "sealed": seal(key_b64, content)}}
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
        digest(tag) if tag else "",
    )


def compose_number(badge: int) -> tuple[bytes, str]:
    """`(payload, apns-collapse-id)` of the number for the app's icon alone: the phone shows no
    notification and makes no sound (MIP-4121). A later number replaces one that still waits."""
    return json.dumps({"aps": {"badge": badge}}, separators=(",", ":")).encode(), digest("number")


def compose_ring(
    *, key_b64: str, name: str, chat: str, huddle_id, channel_id, url: str, call_pass: str
) -> bytes:
    """The payload of a call. `chat` is the chat's name, "" in a direct message. `call_pass` lets
    the phone ask whether it still rings, and decline (`push_rings`)."""
    content = {
        "name": _cut(name, _TITLE_MAX),
        "chat": _cut(chat, _TITLE_MAX),
        "huddle": str(huddle_id),
        "channel": str(channel_id),
        "url": url if len(url or "") <= _URL_MAX else "",
        "pass": call_pass,
    }
    sealed = seal(key_b64, content, context=RING_CONTEXT)
    payload = {"aps": {}, "genos": {"v": VERSION, "sealed": sealed}}
    return json.dumps(payload, separators=(",", ":")).encode()
