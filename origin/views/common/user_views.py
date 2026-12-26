import json
import logging
import time

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apis.llm_catalog import EFFORTS
from apis.request_id import describe_exception
from origin.models.common.item_activity_models import purge_for_user as purge_item_activity
from origin.models.common.member_importance_models import (
    purge_for_user as purge_importance,
)
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster
from origin.search_engine.llm.choice import is_held_back
from origin.search_engine.shared_answers import (
    purge_team_lane_for_user,
    reshare_team_lane_in_background,
)
from origin.serializers.common.user_serializers import UserSerializer
from origin.services import recent_auth
from origin.services.calendar_sync import (
    LINK_ONLY_FIELDS,
    get_google_connected_account,
    sync_task_event,
)
from origin.services.security_events import record_security_event
from origin.services.throttles import ExportThrottle, WindowRateThrottle, with_defaults
from origin.services.user_time import is_valid_timezone, user_today
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.common.object_body import TEXT_PARSERS
from origin.views.utils.upload_validation import check_image_upload

logger = logging.getLogger(__name__)


#############################
# User views
#############################

# What the profile editor may change, and nothing else (MIP-742). An
# allow-list, not a deny-list: this path once let a user set their own
# email with no proof of the new address, `is_staff`, groups, permissions
# and `is_active`, and the default parsers accept multipart, so a
# file upload in `profile_image_url` could also skip the avatar endpoint's
# size check. Every key the frontend has ever sent here is listed; anything
# else is refused by name rather than ignored, so a client learns it asked
# for something this path won't do.
PROFILE_EDITABLE_FIELDS = frozenset(
    {
        "username",
        "custom_status",
        "custom_status_expiry",
        "is_offline_forced",
        "role",
        "current_location",
        "location_shared",
        "about_me",
    }
)


class UserProfileView(AuthenticatedAPIView):
    def put(self, request):
        request_user_id = request.user.id

        if not isinstance(request.data, dict):
            return Response(
                {"error": "Send the fields to change as an object."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        refused = sorted(set(request.data.keys()) - PROFILE_EDITABLE_FIELDS - {"user_id"})
        if refused:
            return Response(
                {
                    "error": f"These fields can't be changed here: {', '.join(refused)}.",
                    "fields": refused,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_id = request.data.get("user_id")

        if not user_id:
            return Response(
                {"error": "user_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        else:
            if str(request_user_id) != str(user_id):
                return Response(
                    {"error": "Only owner can update user info."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        user = CustomUser.objects.get(id=user_id)

        update_data = request.data.copy()
        # Remove None values from the update_data so an unspecified field is
        # never written as null. EXCEPT the fields below, whose explicit null
        # is a meaningful "clear this" the client must be able to send — for
        # them, null is distinct from "not supplied". `custom_status_expiry`
        # is cleared to null when a status is set with no expiry (Slack's
        # "Don't clear") or when it auto-clears on expiry; other nullable
        # fields (e.g. current_location) are cleared with "" instead, which is
        # not None and so already survives this strip.
        NULLABLE_UPDATE_FIELDS = {"custom_status_expiry"}
        for key, val in request.data.items():
            if val is None and key not in NULLABLE_UPDATE_FIELDS:
                update_data.pop(key)

        # Display-name edits: trim and reject empty / whitespace-only so a
        # hand-crafted request can't blank out or pad the visible name. The
        # `partial=True` serializer below already enforces `max_length=50`
        # and rejects an empty string, but it would happily store "   ";
        # this mirrors the server-side non-empty guard on team / project
        # rename. `username` is intentionally NOT unique, so no collision
        # check (unlike team_name / project_name).
        if "username" in update_data:
            cleaned = (update_data.get("username") or "").strip()
            if not cleaned:
                return Response(
                    {"error": "username cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            update_data["username"] = cleaned

        serializer = UserSerializer(user, data=update_data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserProfileImageView(AuthenticatedAPIView):
    parser_classes = [MultiPartParser]

    def put(self, request):
        request_user_id = request.user.id
        user_profile_image = request.FILES.get("user_profile_image")

        if user_profile_image is None:
            return Response(
                {"error": "user_profile_image is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Tier size limit, then a raster sniff; stored under a generated
        # name. See `upload_validation`.
        upload, res = check_image_upload(request.user, user_profile_image)
        if res:
            return res

        user_data = CustomUser.objects.get(id=request_user_id)

        # Best-effort cleanup of the previous profile image file. Every
        # upload is stored under a new generated name, so without this the
        # old file stays on Railway's media volume forever: an unbounded
        # disk-bloat leak per user. Wrapped in a try so a missing-on-disk
        # file doesn't block the legitimate upload from succeeding.
        previous_file = user_data.profile_image_url
        if previous_file and previous_file.name:
            try:
                previous_file.delete(save=False)
            except Exception as err:  # pragma: no cover - best-effort cleanup
                logger.warning(
                    "Failed to delete previous profile image: %s", describe_exception(err)
                )

        # Only update the FileField
        new_profile_image_data = {
            "profile_image_url": upload.file,
        }

        serializer = UserSerializer(user_data, data=new_profile_image_data, partial=True)
        if serializer.is_valid():
            saved_user = serializer.save(profile_image_size_bytes=upload.size_bytes)

            # `profile_image_url.name` is already the storage path that
            # Django actually wrote (relative to MEDIA_ROOT and reflecting
            # any `get_available_name` rename). Mirror it onto
            # `profile_image_file_name` directly instead of rebuilding the
            # path from `request_user_id` + last segment — the rebuild was
            # equivalent today but coupled to `user_profile_image_path`'s
            # exact `user_profiles/<uuid>/<file>` shape, so any future
            # tweak to that helper would silently drift the served URL.
            #
            # Append `?v=<ms-timestamp>` so the served URL is unique per
            # upload. The generated filename already changes per upload;
            # the suffix also covers rows written before it did, whose
            # fixed `profile.jpg` path made the browser keep serving the
            # cached bytes after a page refresh — even though
            # `myself.avatarImgPath` was re-hydrated from a fresh API
            # response. The query string is ignored by Django's media
            # serving (path matching uses the path part only), and the
            # `profile_image_url` FileField still stores the clean path
            # so the next upload's `delete(save=False)` finds the file.
            cache_buster = int(time.time() * 1000)
            saved_user.profile_image_file_name = (
                f"{saved_user.profile_image_url.name}?v={cache_buster}"
            )
            saved_user.save(update_fields=["profile_image_file_name"])

            return Response(UserSerializer(saved_user).data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AutoCloseOnPrMergePreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's "auto-close task on PR merge"
    preference. Operates on `request.user`; no user_id is accepted or
    required, so a leaked token can't toggle someone else's setting.

    Returns and accepts a single boolean field `auto_close_on_pr_merge`.
    """

    def get(self, request):
        return Response(
            {"auto_close_on_pr_merge": bool(request.user.auto_close_on_pr_merge)},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("auto_close_on_pr_merge")
        if not isinstance(value, bool):
            return Response(
                {"error": "auto_close_on_pr_merge must be a boolean."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.auto_close_on_pr_merge = value
        request.user.save(update_fields=["auto_close_on_pr_merge"])
        return Response(
            {"auto_close_on_pr_merge": value},
            status=status.HTTP_200_OK,
        )


class SpotlightWebSearchPreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's "Spotlight web search" preference.
    Operates on `request.user`; no user_id is accepted, so a leaked token
    can't toggle someone else's setting.

    Persisting this server-side (rather than only in browser localStorage)
    is what makes the toggle follow the user across devices/sessions — the
    Spotlight client reads it on load and forwards `allow_web_search` on
    each agent ask. Returns and accepts a single boolean field
    `spotlight_web_search_enabled`.
    """

    def get(self, request):
        return Response(
            {"spotlight_web_search_enabled": bool(request.user.spotlight_web_search_enabled)},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("spotlight_web_search_enabled")
        if not isinstance(value, bool):
            return Response(
                {"error": "spotlight_web_search_enabled must be a boolean."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.spotlight_web_search_enabled = value
        request.user.save(update_fields=["spotlight_web_search_enabled"])
        return Response(
            {"spotlight_web_search_enabled": value},
            status=status.HTTP_200_OK,
        )


class UiSettingsPreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's cross-device UI settings blob.

    Backs `CustomUser.ui_settings` — a schemaless bag of preferences
    (theme, locale, chat bubble style, sidebar item visibility, …) the
    frontend `useUiSettings` provider owns. Scoped to `request.user`; no
    user_id is accepted, so a leaked token can't rewrite someone else's
    settings.

    Persisting these server-side (rather than only in browser
    localStorage) is what makes them follow the user across
    devices/sessions.

    GET returns `{ "ui_settings": { ... } }`. PATCH SHALLOW-MERGES the
    posted keys into the stored object (send only what changed; omitted
    keys are left as-is), so two independent settings screens don't
    clobber each other. A key whose value is `null` is DELETED from the
    blob — that's how the client resets a preference to its built-in
    default. Values must be JSON scalars or a flat array/object of them;
    the store is deliberately shallow and small, not a document db.
    """

    # Reject a payload that could bloat the row or smuggle in a deep,
    # unbounded structure. Generous enough for every real preference.
    _MAX_KEYS = 100
    _MAX_KEY_LEN = 128
    _MAX_SERIALIZED_BYTES = 16 * 1024

    def get(self, request):
        settings_blob = request.user.ui_settings
        if not isinstance(settings_blob, dict):
            settings_blob = {}
        return Response({"ui_settings": settings_blob}, status=status.HTTP_200_OK)

    # Sort rules are an ordered list of {field, direction} (MIP-2763). Only these
    # keys may hold a list of objects, and only a short one.
    _OBJECT_LIST_KEYS = frozenset({"taskTableSortTiers", "sprintBoardSortTiers"})
    _MAX_OBJECT_LIST = 10

    def _object_list_ok(self, value) -> bool:
        return (
            isinstance(value, list)
            and len(value) <= self._MAX_OBJECT_LIST
            and all(isinstance(v, dict) and self._value_ok(v) for v in value)
        )

    def _value_ok(self, value) -> bool:
        """A value is storable if it's a JSON scalar, or a flat list /
        dict whose members are all scalars. One level deep only — the
        blob is a preference bag, not a document store."""
        if value is None or isinstance(value, (bool, int, float, str)):
            return True
        if isinstance(value, list):
            return all(v is None or isinstance(v, (bool, int, float, str)) for v in value)
        if isinstance(value, dict):
            return all(
                isinstance(k, str) and (v is None or isinstance(v, (bool, int, float, str)))
                for k, v in value.items()
            )
        return False

    def patch(self, request):
        patch = request.data
        if not isinstance(patch, dict) or not patch:
            return Response(
                {"error": "Request body must be a non-empty object of settings to merge."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(patch) > self._MAX_KEYS:
            return Response(
                {"error": f"Too many keys (max {self._MAX_KEYS})."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        for key, value in patch.items():
            if not isinstance(key, str) or not key or len(key) > self._MAX_KEY_LEN:
                return Response(
                    {"error": f"Invalid settings key: {key!r}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not (
                self._value_ok(value)
                or (key in self._OBJECT_LIST_KEYS and self._object_list_ok(value))
            ):
                return Response(
                    {
                        "error": f"Unsupported value for {key!r} — use JSON scalars or a flat list/object."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Under a lock: two saves at once (another setting, the link to the Mac app) must not write
        # back the state from before the other.
        with transaction.atomic():
            row = CustomUser.objects.select_for_update().only("ui_settings").get(pk=request.user.pk)
            merged = dict(row.ui_settings) if isinstance(row.ui_settings, dict) else {}
            for key, value in patch.items():
                # `null` deletes the key so the client can reset a preference
                # to its built-in default rather than pinning an explicit one.
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value

            if len(json.dumps(merged).encode("utf-8")) > self._MAX_SERIALIZED_BYTES:
                return Response(
                    {"error": "Settings blob too large."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.ui_settings = merged
            row.save(update_fields=["ui_settings"])
        request.user.ui_settings = merged
        return Response({"ui_settings": merged}, status=status.HTTP_200_OK)


class AutoSyncTasksToCalendarPreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's "auto-sync task due dates to
    Google Calendar" preference. Mirrors `AutoCloseOnPrMergePreferenceView`
    in shape — single boolean field, scoped to `request.user`.

    Toggling OFF is non-destructive: existing linked events stay on
    Google. Toggling back ON resumes syncing those events rather than
    re-creating them. Deletions on Google never propagate back —
    one-way sync is the whole point of this preference.
    """

    def get(self, request):
        return Response(
            {"auto_sync_tasks_to_calendar": bool(request.user.auto_sync_tasks_to_calendar)},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("auto_sync_tasks_to_calendar")
        if not isinstance(value, bool):
            return Response(
                {"error": "auto_sync_tasks_to_calendar must be a boolean."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.auto_sync_tasks_to_calendar = value
        request.user.save(update_fields=["auto_sync_tasks_to_calendar"])
        return Response(
            {"auto_sync_tasks_to_calendar": value},
            status=status.HTTP_200_OK,
        )


class TimezonePreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's IANA timezone.

    Same shape as the boolean preference views above: scoped to
    `request.user`, no user_id accepted, so a leaked token can't rewrite
    someone else's zone.

    Written by the client from `Intl.DateTimeFormat().resolvedOptions()
    .timeZone` rather than typed by the user. That is why an unrecognised
    value is stored as NULL and 200s instead of 400ing: a browser reporting
    something this Python's tzdata doesn't know is not a client bug the user
    can act on, and failing the boot-time sync over it would be worse than
    falling back to server time. The response echoes what was actually
    stored, so the client can tell the difference.

    `""` / `null` is a legitimate value meaning "don't know" — see the field
    comment on `CustomUser.timezone` for why that is distinct from "UTC".
    """

    def get(self, request):
        return Response(
            {"timezone": request.user.timezone or ""},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("timezone")
        if value is not None and not isinstance(value, str):
            return Response(
                {"error": "timezone must be a string."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        name = (value or "").strip()
        if name and not is_valid_timezone(name):
            logger.info(
                "[timezone] rejecting unknown zone %r for user %s; storing null",
                name[:64],
                request.user.pk,
            )
            name = ""
        stored = name or None
        if request.user.timezone != stored:
            request.user.timezone = stored
            request.user.save(update_fields=["timezone"])
        return Response(
            {"timezone": stored or ""},
            status=status.HTTP_200_OK,
        )


# The locales the product ships (mirrors `src/i18n/locales/` in the
# frontend). Anything else stores NULL, same posture as an unknown
# timezone below-vs-above: the value is machine-reported, not user-typed.
_KNOWN_LANGUAGES = {"en", "ja", "zh", "ar", "hi", "fr", "es"}


class LanguagePreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's UI language ("en", "ja", ...).

    Written by the client from its active i18n locale at boot — the exact
    counterpart of `TimezonePreferenceView` above, with the same
    store-null-don't-400 posture for unrecognised values. NULL means
    UNKNOWN; server-side consumers (the notification email templates)
    fall back to English.
    """

    def get(self, request):
        return Response(
            {"language": request.user.language or ""},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("language")
        if value is not None and not isinstance(value, str):
            return Response(
                {"error": "language must be a string."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        name = (value or "").strip().lower()
        if name and name not in _KNOWN_LANGUAGES:
            # Accept a regioned tag ("en-US") by its primary subtag before
            # giving up on it.
            name = name.split("-")[0]
        if name and name not in _KNOWN_LANGUAGES:
            logger.info(
                "[language] rejecting unknown locale %r for user %s; storing null",
                name[:32],
                request.user.pk,
            )
            name = ""
        stored = name or None
        if request.user.language != stored:
            request.user.language = stored
            request.user.save(update_fields=["language"])
        return Response(
            {"language": stored or ""},
            status=status.HTTP_200_OK,
        )


class LlmModelPreferenceView(AuthenticatedAPIView):
    """GET / PATCH the calling user's LLM provider + model preference.

    Same shape as `AutoCloseOnPrMergePreferenceView` — scoped to
    `request.user`, no `user_id` accepted, so a leaked token can't
    rewrite someone else's choice.

    Both fields are optional strings; empty string means "use the
    server default" (env-driven `LLM_PROVIDER` / `GEMINI_MODEL` /
    `CLAUDE_MODEL`). A held-back provider (`llm.choice.is_held_back`,
    Claude and GPT) is refused. Model validation is lenient on purpose — the
    request-time resolver in `llm/choice.py` falls back to the server
    default with a warning if the saved value isn't in the current
    `MODEL_CATALOG`, so removing a model from the catalog doesn't
    brick existing users.
    """

    def get(self, request):
        return Response(
            {
                "provider": request.user.preferred_llm_provider or "",
                "model": request.user.preferred_llm_model or "",
                "effort": request.user.preferred_llm_effort or "",
            },
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        if request.user.is_demo:
            # A demo visitor runs on the default model whatever they save (MIP-2341: the ask
            # resolves the pin server-side and reads none of these), so nothing is stored and the
            # answer says what is stored: nothing.
            return Response(
                {
                    "provider": request.user.preferred_llm_provider or "",
                    "model": request.user.preferred_llm_model or "",
                    "effort": request.user.preferred_llm_effort or "",
                },
                status=status.HTTP_200_OK,
            )
        provider = request.data.get("provider", "")
        # `model` and `effort` are both OPTIONAL and independent: the
        # legacy FE PATCHes (provider, model), the effort FE PATCHes
        # (provider, effort). An ABSENT key must not clear the other
        # field — key presence, not value, decides what's written — so
        # both UIs coexist across the deploy window.
        model_given = "model" in request.data
        model = request.data.get("model", "")
        effort_given = "effort" in request.data
        effort = request.data.get("effort", "")
        if (
            not isinstance(provider, str)
            or not isinstance(model, str)
            or not isinstance(effort, str)
        ):
            return Response(
                {"error": "provider, model and effort must be strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        provider = provider.strip().lower()
        model = model.strip()
        effort = effort.strip().lower()
        # Reject obviously wrong provider values up front. Specific
        # model strings are NOT validated here — see docstring.
        # Keep this in sync with `resolve_user_choice`'s allowlist in
        # llm/choice.py and with MODEL_CATALOG's providers — the picker
        # is fed by the catalog, so a provider missing HERE renders a
        # selectable model that 400s on save.
        if provider and provider not in ("gemini", "claude", "openai"):
            return Response(
                {"error": "provider must be 'gemini', 'claude', 'openai', or empty."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if is_held_back(provider):
            return Response(
                {"error": "Claude and GPT models are not offered yet. Use 'gemini' or empty."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Effort IS strictly validated (unlike model): it's a closed
        # vocabulary we own, not a churning catalog — an unknown value
        # here is a client bug, not a stale preference. "auto" (§5.3
        # adaptive effort) is always ACCEPTED at write time even while
        # AGENT_AUTO_EFFORT is off: with the flag off it resolves like
        # an unset preference, so a saved "auto" is never a brick — the
        # same lenience the model field gets for catalog churn.
        if effort and effort not in EFFORTS and effort != "auto":
            return Response(
                {"error": "effort must be 'low', 'medium', 'high', 'auto', or empty."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.preferred_llm_provider = provider
        update_fields = ["preferred_llm_provider"]
        if model_given:
            request.user.preferred_llm_model = model
            update_fields.append("preferred_llm_model")
            if not effort_given:
                # A model write WITHOUT an effort key = a LEGACY client
                # spoke, and that write is the user's newest intent. A
                # previously saved explicit effort must not keep
                # overriding it — reset to "" (= derive from the model's
                # rung), which resolves to exactly the model that client
                # just saved.
                request.user.preferred_llm_effort = ""
                update_fields.append("preferred_llm_effort")
        if effort_given:
            request.user.preferred_llm_effort = effort
            update_fields.append("preferred_llm_effort")
        request.user.save(update_fields=update_fields)
        return Response(
            {
                "provider": provider,
                "model": request.user.preferred_llm_model or "",
                "effort": request.user.preferred_llm_effort or "",
            },
            status=status.HTTP_200_OK,
        )


CONTENT_LENGTHS = ("short", "standard", "long")


class ContentLengthPreferenceView(AuthenticatedAPIView):
    """GET / PATCH /api/v2/user/preferences/content-length/

    How much CONTENT Genos writes for the caller (MIP-905): the bodies of the tasks,
    milestones and notes it creates or edits, and the plans it proposes. Chat answers stay
    concise at every level. `short`, `standard` (today's behaviour, the default) or `long`.
    Scoped to `request.user`, like the other preference views.

    Body (PATCH): `{"content_length": "short" | "standard" | "long"}`, exactly one of those
    strings (anything else is a 400; unlike `effort`, an empty string is not a way to reset it,
    send "standard"). The value is stored whatever `AGENT_CONTENT_LENGTH` says: the in-app agent
    only acts on it while that flag is on, so saving it can never change a run by itself.
    """

    def get(self, request):
        return Response(
            {"content_length": request.user.preferred_content_length or "standard"},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("content_length")
        if not isinstance(value, str) or value.strip().lower() not in CONTENT_LENGTHS:
            return Response(
                {"error": "content_length must be 'short', 'standard' or 'long'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        value = value.strip().lower()
        request.user.preferred_content_length = value
        request.user.save(update_fields=["preferred_content_length"])
        return Response({"content_length": value}, status=status.HTTP_200_OK)


class ShareAnswersPreferenceView(AuthenticatedAPIView):
    """GET / PATCH /api/v2/user/preferences/share-answers/

    "Let my answers help teammates." Whether a completed Spotlight answer of
    the caller may be collected into the team-shared "Previous answer" lane
    (shown anonymously to teammates who can see all of the answer's
    sources). Default True, which is what every account did before the
    choice existed. Scoped to `request.user`, like the other preference views.

    Body (PATCH): `{"share_answers_with_team": true | false}`, a real JSON
    boolean (anything else is a 400).

    Turning it OFF also purges, at once, every answer of the caller's that is
    already in the team lane (best-effort: an unreachable search index is
    logged and the periodic orphan sweep removes the chunks afterwards; the
    preference is saved either way). The caller's private conversation memory
    is untouched.

    Turning it back ON (a real false -> true change; a PATCH that leaves it
    true does nothing more) re-collects the caller's answers right then, so
    "Answers shared with your team" and what teammates can find agree again.
    After the commit, a background thread feeds the caller's newest
    `shared_answers.RESHARE_SCAN_LIMIT` completed runs through the chunker's
    own rule (`judge_run`) into the index; the response does not wait for it.
    Runs older than that bound, and anything the job could not index (the
    index or embedder unreachable, the process restarted mid-job), come back on
    the next reindex that visits them: runs from the last few minutes on the
    next incremental pass, anything older on a full `opensearch_reindex` (or
    on the next off -> on). The preference is saved either way. Answers the
    caller withdrew one by one stay withdrawn.
    """

    def get(self, request):
        return Response(
            {"share_answers_with_team": bool(request.user.share_answers_with_team)},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("share_answers_with_team")
        if not isinstance(value, bool):
            return Response(
                {"error": "share_answers_with_team must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user_id = str(request.user.id)
        with transaction.atomic():
            # Read the stored value under a row lock, so "did it really change"
            # is decided in turn even when two requests race.
            was_on = (
                CustomUser.objects.select_for_update()
                .values_list("share_answers_with_team", flat=True)
                .get(pk=request.user.pk)
            )
            request.user.share_answers_with_team = value
            request.user.save(update_fields=["share_answers_with_team"])
            if not value:
                # Every time it is set to false, not only on the change: a
                # repeat is the user's way to retry a purge that failed.
                transaction.on_commit(lambda: purge_team_lane_for_user(user_id))
            elif not was_on:
                # Only on the change to true: re-collecting costs an embedding
                # call per answer, and a PATCH that keeps it true has nothing
                # to catch up on. After the commit, so a rollback starts
                # nothing and the job reads the new value.
                transaction.on_commit(lambda: reshare_team_lane_in_background(user_id))
        return Response({"share_answers_with_team": value}, status=status.HTTP_200_OK)


class MemberEventsPreferenceView(AuthenticatedAPIView):
    """GET / PATCH /api/v2/user/preferences/member-events/

    "Notice what my AI apps open" (MIP-1143). Whether Genos notes which tasks, notes,
    projects and chats the caller's connected AI apps open or change over MCP: markers
    (`MemberEvent`) with an item reference, read or write, a time and the app's name,
    never any text, visible only to the caller, kept 180 days. Default True. Scoped to
    `request.user`, like the other preference views.

    The same switch covers the caller's own changes that nothing else saves (MIP-1085):
    collaborators added or removed, dependencies added or removed, to-dos edited or
    deleted, notes shared or unshared. Item and person ids only, never a title. Off notes
    none of it.

    Body (PATCH): `{"member_events_enabled": true | false}`, a real JSON boolean (anything
    else is a 400).

    Turning it OFF also deletes every marker of the caller, in the same transaction as the
    flag (so a failure leaves neither half done), and the recorder reads the flag in the
    statement it writes with, so nothing is noted after the commit. Every PATCH to false
    purges, not only the change: a repeat is harmless. Turning it back on starts fresh:
    nothing is back-filled (the per-day table, MIP-1084, begins at today as well).
    """

    def get(self, request):
        return Response(
            {"member_events_enabled": bool(request.user.member_events_enabled)},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        value = request.data.get("member_events_enabled")
        if not isinstance(value, bool):
            return Response(
                {"error": "member_events_enabled must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            # The row lock the recorder's `FOR SHARE` waits on: a call that is writing right
            # now finishes first and is purged below; one that starts later sees the flag.
            locked = CustomUser.objects.select_for_update().filter(pk=request.user.pk).first()
            was_enabled = bool(locked.member_events_enabled) if locked else False
            request.user.member_events_enabled = value
            request.user.save(update_fields=["member_events_enabled"])
            if not value:
                request.user.member_events.all().delete()
                purge_item_activity(request.user.pk)  # the per-day table (MIP-1084)
                purge_importance(request.user.pk)  # what they marked and tuned (MIP-1087)
            elif not was_enabled:
                # Back on: the per-day table starts TOMORROW. Today's row would be built from
                # task history (it exists there whatever the switch says), so it would bring
                # back what happened while recording was off (MIP-1229). Today's events are
                # still counted live in the ranking; only today's stored row is skipped.
                from origin.services import item_activity  # noqa: PLC0415 - heavy, rarely needed

                item_activity.start_fresh(str(request.user.pk), through_today=True)
        return Response({"member_events_enabled": value}, status=status.HTTP_200_OK)


class CalendarSyncBackfillView(AuthenticatedAPIView):
    """POST one-shot backfill of the calling user's open future-dated
    tasks to Google Calendar.

    Pre-conditions:
      - `auto_sync_tasks_to_calendar` is True.
      - The user has a connected Google account.
    Returns `{synced: <count>}` for the UI to surface a confirmation
    toast. Errors on individual tasks are logged and skipped — the
    response count reflects only successful syncs. No pagination —
    individual users rarely have more than a few hundred open tasks.
    """

    def post(self, request):
        if not request.user.auto_sync_tasks_to_calendar:
            return Response(
                {"detail": "preference_disabled"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        account = get_google_connected_account(request.user)
        if account is None:
            return Response(
                {"detail": "google_not_connected"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Open, future-dated tasks assigned to this user. "Open" =
        # not soft-deleted. Past-due tasks are skipped to avoid
        # cluttering the user's calendar with backlog — the signal
        # will catch them next time they're edited.
        # The caller's own future tasks — personal scope, so "today"
        # means the caller's today. On UTC this skipped a task due
        # today for any user already past midnight locally.
        today = user_today(request.user)
        tasks = TaskMaster.objects.filter(
            assignee=request.user,
            is_deleted=False,
            due_date__gte=today,
        ).only(
            "pk", "title", "status", "due_date", "linked_calendar_event_id", "linked_calendar_id"
        )
        created = 0
        patched = 0
        cleared = 0
        for task in tasks:
            try:
                outcome = sync_task_event(account, task)
                # Save when link columns changed (create stored a new
                # id, or the link was cleared because Google's event
                # was deleted/cancelled). "patched" leaves the model
                # untouched; "failed" was already logged.
                if outcome in ("created", "cleared"):
                    task.save(update_fields=list(LINK_ONLY_FIELDS))
                # Three-way split so the UI can tell the user what
                # actually happened. "cleared" counts a task whose
                # upstream event was missing — surfaced separately
                # because the user would otherwise wonder why
                # "patched" showed up when no events exist.
                if outcome == "created":
                    created += 1
                elif outcome == "patched":
                    patched += 1
                elif outcome == "cleared":
                    cleared += 1
            except Exception:
                # Defensive — sync_task_event already swallows
                # transport errors, but any unexpected exception
                # shouldn't kill the whole backfill.
                continue
        return Response(
            # `synced` is the convenience total of real syncs
            # (excludes cleared/failed). Frontend uses all four
            # counts to compose an accurate toast.
            {
                "created": created,
                "patched": patched,
                "cleared": cleared,
                "synced": created + patched,
            },
            status=status.HTTP_200_OK,
        )


class AccountDeletionThrottle(WindowRateThrottle):
    """Per person, for the DELETE alone: it takes the password. Refuses while the cache is down."""

    rate = "30/hour"
    scope = "account_delete"
    methods = frozenset({"DELETE"})
    fail_closed = True


class AccountDeletionView(AuthenticatedAPIView):
    """DELETE the calling user's own account (GDPR/CCPA erasure).

    GET reports whether deletion is currently possible, so the UI can
    explain the ownership blocker BEFORE the user commits rather than
    after, and whether deleting ends a paid plan. DELETE performs it.

    Two guards, both deliberate:

      * `confirm` must be the literal string "DELETE" — this endpoint is
        irreversible and must not be reachable by a mis-fired request.
      * users who have a password must re-supply it. OAuth-only accounts
        have no usable password (`set_unusable_password` at signup), so
        requiring one would lock them out of erasure entirely; their
        session itself is the proof of identity.

    Scoped to `request.user` and takes no user id, so a leaked token can
    never delete somebody else.
    """

    parser_classes = TEXT_PARSERS
    throttle_classes = with_defaults(AccountDeletionThrottle)

    def get(self, request):
        from origin.services.account_deletion import blocking_owned_teams, ends_paid_plan

        blocking = blocking_owned_teams(request.user)
        return Response(
            {
                "can_delete": not blocking,
                "requires_password": request.user.has_usable_password(),
                "ends_paid_plan": ends_paid_plan(request.user),
                "blocking_teams": [
                    {"teamId": str(t.team_id), "teamName": t.team_name} for t in blocking
                ],
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request):
        from origin.services.account_deletion import (
            BillingCancelFailed,
            OwnershipTransferRequired,
            delete_account,
        )

        if request.data.get("confirm") != "DELETE":
            return Response(
                {"error": 'confirm must be the string "DELETE".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if request.user.has_usable_password():
            password = request.data.get("password") or ""
            if not request.user.check_password(password):
                logger.warning("[account] deletion refused, bad password user=%s", request.user.pk)
                recent_auth.note_failure(request.user, request)
                return Response(
                    {"error": "Password is incorrect."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        try:
            summary = delete_account(request.user)
        except OwnershipTransferRequired as exc:
            return Response(
                {
                    "error": "Transfer ownership of your teams before deleting your account.",
                    "blocking_teams": [
                        {"teamId": str(t.team_id), "teamName": t.team_name} for t in exc.teams
                    ],
                },
                status=status.HTTP_409_CONFLICT,
            )
        except BillingCancelFailed:
            # Nothing was erased: the subscription is cancelled first, and it could not be.
            return Response(
                {
                    "error": "We could not cancel your subscription, so your account was not "
                    "deleted. Please try again in a minute.",
                    # Lets the app show its own translated "try again" line (MIP-2287).
                    "code": "subscription_cancel_failed",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(summary, status=status.HTTP_200_OK)


class AccountExportView(AuthenticatedAPIView):
    """POST: the calling user's own data as a JSON download (GDPR Art. 15/20).

    Scoped to `request.user` — no user id is accepted, so this can never
    be pointed at somebody else. See `services/account_export.py` for
    what is included and the deliberate exclusion of team-owned content
    authored by other people.
    """

    parser_classes = TEXT_PARSERS
    throttle_classes = with_defaults(ExportThrottle)

    def post(self, request):
        """The password (or passkey) again first, as for an API key: this is everything at once.
        A POST because the proof travels in the body."""
        from django.http import JsonResponse

        from origin.services import signin_notice
        from origin.services.account_export import build_export

        if refused := recent_auth.sensitive_refusal(request):
            return refused
        document = build_export(request.user)
        response = JsonResponse(document, json_dumps_params={"indent": 2, "ensure_ascii": False})
        stamp = timezone.now().strftime("%Y%m%d")
        response["Content-Disposition"] = f'attachment; filename="genos-export-{stamp}.json"'
        logger.info(
            "[account] export generated user=%s counts=%s", request.user.pk, document["counts"]
        )
        # Also raises the export alert (see `services/security_events`).
        record_security_event(
            SecurityAction.EXPORT,
            request=request,
            target_type="user",
            target_id=request.user.pk,
            target_label=request.user.email,
            metadata={"counts": document["counts"]},
        )
        signin_notice.data_downloaded(request)
        return response
