import hashlib
import re

from django.db.models import Count, Max, Q
from django.http import FileResponse, Http404
from django.utils.cache import get_conditional_response
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

from origin.models.common.team_emoji_models import TeamEmojiMaster
from origin.models.common.team_models import TeamMaster
from origin.services import emoji_pictures, stored_files
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.image_sanitize import PictureNotCleaned, strip_image_metadata
from origin.views.utils.scope_guards import require_team_member_or_response
from origin.views.utils.upload_limits import check_upload_room
from origin.views.utils.upload_validation import (
    IMAGE_SNIFFERS,
    picture_busy_response,
    read_head,
)

# Shortcode rule: lowercase, no colons (added at render time). Max 50 so
# `:name:` fits the reaction column (MessageReaction.emoji, CharField(64)).
_NAME_RE = re.compile(r"[a-z0-9_+-]{1,50}")

# Flat cap, deliberately NOT the tier-based `check_upload_size` (whose
# smallest limit is 25 MiB): emoji are rendered dozens of times per
# viewport, so "small" is the feature, not a quota.
MAX_EMOJI_BYTES = 512 * 1024  # 512 KiB

# Both checks must pass: the extension names the stored file (it ends up
# in the URL the frontend bakes into bodies), the sniff stops content
# smuggling (e.g. an HTML file named .png). Every key of IMAGE_SNIFFERS
# is accepted, SVG included.
_ALLOWED_EXT_LABEL = ".png, .jpg, .jpeg, .gif, .webp or .svg"

# Active-content markers rejected in uploaded SVG.
#
# This is DEFENCE IN DEPTH, not the control that makes SVG emoji safe.
# Two properties already close the stored-XSS path, and both must stay
# true if this list is ever relaxed:
#
#   1. `serve_media` (origin/views/common/media_views.py) forces
#      `Content-Disposition: attachment` on every `/media/` response, so
#      navigating straight to an emoji URL downloads it instead of
#      rendering it in the API's origin.
#   2. The frontend only ever renders emoji through `<img src>`
#      (`CustomEmojiImg`), and browsers treat SVG-in-`<img>` as a
#      non-scripted, non-interactive context: no scripts, no external
#      fetches.
#
# A blocklist over XML text can always be evaded (entity encoding,
# namespace tricks), so it is deliberately not load-bearing — it just
# means the obvious hostile file doesn't get stored in the first place.
_SVG_ACTIVE_CONTENT_RE = re.compile(
    rb"<\s*script|<\s*foreignObject|\bon[a-z]+\s*=|javascript\s*:",
    re.IGNORECASE,
)


def _absolute_https_url(request, storage_url):
    """Absolute URL with the X-Forwarded-Proto https fixup.

    Same reasoning as ChannelInlineUploadView: behind the TLS-terminating
    proxy `request.scheme` is "http", and the URL gets baked verbatim
    into BlockNote bodies, where an http:// URL breaks the https SPA.
    """
    url = request.build_absolute_uri(storage_url)
    if request.headers.get("X-Forwarded-Proto") == "https" and url.startswith("http://"):
        url = "https://" + url[len("http://") :]
    return url


def _serialize_emoji(request, emoji: TeamEmojiMaster) -> dict:
    return {
        "emojiId": emoji.emoji_id,
        "name": emoji.name,
        "url": _absolute_https_url(request, emoji.image.url),
        "createdBy": str(emoji.created_by_id) if emoji.created_by_id else None,
        "tsCreatedAt": emoji.ts_created_at.isoformat() if emoji.ts_created_at else None,
        # Global defaults (team=NULL, seed_default_emoji). The picker /
        # `:` suggestions / reactions use them like any other emoji, but
        # the Settings management panel hides them — defaults aren't
        # user-managed custom emoji.
        "isDefault": emoji.team_id is None,
    }


# Bump when `_serialize_emoji` changes shape, so no browser keeps the old one.
_CATALOG_FORMAT = 2


def _catalog_etag(request, team, pictures) -> str:
    """A version of the team's catalog from one query: every upload, delete (soft: it moves
    `ts_updated_at`), purge and default sync changes it. The URLs carry the request's host, so
    that is part of it."""
    rows = TeamEmojiMaster.objects.filter(Q(team=team) | Q(team__isnull=True)).aggregate(
        total=Count("emoji_id"),
        live=Count("emoji_id", filter=Q(is_deleted=False)),
        newest=Max("emoji_id"),
        changed=Max("ts_updated_at"),
    )
    parts = (
        _CATALOG_FORMAT,
        pictures,
        team.team_id,
        _absolute_https_url(request, "/"),
        *rows.values(),
    )
    return f'"{hashlib.sha256(repr(parts).encode()).hexdigest()[:32]}"'


class TeamEmojiView(AuthenticatedAPIView):
    """Team custom emoji catalog. POST uploads (any team member), GET
    lists active emoji, DELETE soft-deletes (uploader only — the file is
    kept so bodies that baked its URL keep rendering). No PUT: renaming
    would strand the baked `:name:` in reactions, so rename = delete +
    re-upload, like Slack."""

    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        team_id = request.data.get("team_id")
        name = (request.data.get("name") or "").strip().lower()
        file = request.FILES.get("file")

        if not team_id or not name or file is None:
            return Response(
                {"error": "team_id, name and file are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if refused := require_team_member_or_response(request.user, team_id):
            return refused
        team = TeamMaster.objects.get(team_id=team_id)

        if not _NAME_RE.fullmatch(name):
            return Response(
                {"error": "name must be 1-50 chars of a-z, 0-9, _, + or -."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if file.size > MAX_EMOJI_BYTES:
            return Response(
                {"error": "Emoji images must be 512 KB or smaller."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        if res := check_upload_room(request.user, file):
            return res

        ext = (file.name or "").rsplit(".", 1)[-1].lower() if "." in (file.name or "") else ""
        sniffer = IMAGE_SNIFFERS.get(ext)
        if sniffer is None:
            return Response(
                {"error": f"Emoji images must be {_ALLOWED_EXT_LABEL}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not sniffer(read_head(file)):
            return Response(
                {"error": "File content does not match its extension."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # SVG only: scan the WHOLE document, not just the sniff window —
        # the payload is usually far past the first KiB. Affordable here
        # because MAX_EMOJI_BYTES already caps the read at 512 KiB.
        if ext == "svg":
            body = file.read()
            file.seek(0)
            if _SVG_ACTIVE_CONTENT_RE.search(body):
                return Response(
                    {"error": "SVG emoji must not contain scripts or event handlers."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if TeamEmojiMaster.objects.filter(team=team, name=name, is_deleted=False).exists():
            return Response(
                {"error": "An emoji with this name already exists in the team."},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            strip_image_metadata(file)  # MIP-2234; before the size is recorded
        except PictureNotCleaned:
            return picture_busy_response()
        stored_files.mark_owner(file, request.user)
        emoji = TeamEmojiMaster(
            team=team, name=name, created_by=request.user, image_size_bytes=file.size
        )
        # Transient carrier read by the model's upload_to path builder;
        # the client filename itself is discarded there.
        emoji.image_ext = ext
        emoji.image.save(f"{name}.{ext}", file, save=True)
        return Response(_serialize_emoji(request, emoji), status=status.HTTP_201_CREATED)

    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if refused := require_team_member_or_response(request.user, team_id):
            return refused
        team = TeamMaster.objects.get(team_id=team_id)

        # The catalog is about 740 rows and 170 KB, asked on every page load (MIP-2748). The
        # browser keeps it and revalidates each time; unchanged is a 304 with no rows read.
        pictures = emoji_pictures.version()
        etag = _catalog_etag(request, team, pictures)
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        unchanged = get_conditional_response(request, etag=etag)
        if unchanged is not None:
            for name, value in headers.items():
                unchanged[name] = value
            return unchanged

        # Team catalog + the global defaults (team=NULL, the curated
        # bundle synced by `seed_default_emoji`). A team emoji with the
        # same name overrides the global one, so a team can "replace" a
        # default by uploading over it.
        team_rows = list(TeamEmojiMaster.objects.filter(team=team, is_deleted=False))
        team_names = {e.name for e in team_rows}
        global_rows = TeamEmojiMaster.objects.filter(team__isnull=True, is_deleted=False).exclude(
            name__in=team_names
        )
        combined = sorted([*team_rows, *global_rows], key=lambda e: e.name)
        return Response(
            {
                "teamEmoji": [_serialize_emoji(request, e) for e in combined],
                # The version of `default-pictures/`: a client that keeps them asks only then.
                "defaultPictures": pictures,
            },
            status=status.HTTP_200_OK,
            headers=headers,
        )

    def delete(self, request):
        emoji_id = request.GET.get("emoji_id") or request.data.get("emoji_id")
        if not emoji_id:
            return Response(
                {"error": "emoji_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            emoji = TeamEmojiMaster.objects.get(emoji_id=emoji_id, is_deleted=False)
        except (TeamEmojiMaster.DoesNotExist, ValueError):
            raise Http404("Emoji not found.")
        if emoji.team_id is None:
            # Global defaults have no uploader; they're managed via
            # `seed_default_emoji`, never through the API.
            return Response(
                {"error": "Default emoji are managed by the server."},
                status=status.HTTP_403_FORBIDDEN,
            )
        # Membership first (existence-hiding for outsiders), then the
        # uploader check (a fellow member gets an honest 403).
        if refused := require_team_member_or_response(request.user, emoji.team_id):
            return refused
        if emoji.created_by_id != request.user.id:
            return Response(
                {"error": "Only the uploader can delete an emoji."},
                status=status.HTTP_403_FORBIDDEN,
            )
        emoji.is_deleted = True
        emoji.save(update_fields=["is_deleted", "ts_updated_at"])
        # The picture stays for the texts that show it, but it is no longer the uploader's to pay for.
        stored_files.release([emoji.image.name], request.user.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class DefaultEmojiPicturesView(AuthenticatedAPIView):
    """Small pictures of all built-in emoji in one file (`emoji_pictures`, MIP-3752). They are
    every team's, so any signed-in person may have them."""

    def get(self, request):
        version = emoji_pictures.version()
        if version is None:
            raise Http404("There are no built-in emoji.")
        headers = {"ETag": f'"{version}"', "Cache-Control": "private, no-cache"}
        response = get_conditional_response(request, etag=headers["ETag"])
        if response is None:
            response = FileResponse(emoji_pictures.opened(version), content_type="application/json")
        for name, value in headers.items():
            response[name] = value
        return response
