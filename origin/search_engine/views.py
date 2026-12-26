"""REST API for the chunk-based hybrid search engine.

Single endpoint:

    POST /api/v2/search/

Request body (JSON):
    {
      "query":         "payment retry failure",          # required
      "team_id":       "<team uuid>",                     # required
      "entity_types":  ["chat","task","note"],            # optional, default all
      "project_ids":   ["12","31"],                       # optional, default no scoping
      "note_tags":     ["Decision"],                      # optional, only notes with one of these tags
      "chat_id":       "<channel uuid>",                  # optional, only this chat's messages
      "per_message":   true,                              # optional, one result per chat message
      "date_from":     "2026-01-01T00:00:00Z",            # optional
      "date_to":       "2026-05-15T00:00:00Z",            # optional
      "limit":         20,                                # optional, default 20
      "use_vector":    true                               # optional, default true
    }

`chat_id` and `per_message` search chat messages only: `entity_types`, when sent, must then be
`["chat"]`. A `chat_id` that is not a chat the person may read in this team is a 404, the same
answer as an id of nothing.

With `per_message` (MIP-3747) the answer has one row per message, newest first, with every word of
the query in that message, plus `sender_id`, `sender_name`, `sent_at`, `is_thread_reply` and a
top-level `has_more`. It is a search by words only, so `use_vector` and the score thresholds do
not apply. Inside a project chat, the task comments its threads show are results too, each as the
thread message that shows it (MIP-3761). See `message_search`.

The answer carries `"indexing": true` while the team's index is still being built (a new demo
workspace, MIP-3244): an empty answer then does not mean there is nothing to find.

Authenticated `request.user.id` is used as the ACL filter — clients
do not need to pass user_id explicitly.
"""

from rest_framework import permissions, status
from rest_framework.response import Response

from origin.models.chat.unified_models import Channel
from origin.search_engine.message_search import search_messages
from origin.search_engine.metered import metered_request
from origin.search_engine.search import memory_exclude_lanes, search
from origin.search_engine.search_budget import SearchUnavailable, search_slot
from origin.search_engine.shared_answers import readable_hits
from origin.search_engine.team_reindex import is_indexing
from origin.services import ai_consent
from origin.services.archive import mark_archived_hits
from origin.services.channel_scope import can_read_chat
from origin.services.live_projects import gone_project_ids
from origin.services.throttles import SearchThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid, body_object, refuse_non_string_fields
from origin.views.utils.scope_guards import participates_in_team


def _chat_to_search(chat_id, team_id, user_id):
    """The chat `chat_id` names, if the person may read it in this team, else None."""
    channel_id = as_uuid(chat_id)
    if channel_id is None:
        return None
    channel = Channel.objects.filter(id=channel_id, is_deleted=False).first()
    if channel is None or not can_read_chat(channel, team_id, user_id):
        return None
    return channel


def _try_again(error: str) -> Response:
    return Response(
        {"error": error},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Retry-After": "1"},
    )


class SearchView(AuthenticatedAPIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = with_defaults(SearchThrottle)

    def post(self, request):
        data = body_object(request)

        # `.strip()` below is an AttributeError for a query that is not text.
        refusal = refuse_non_string_fields(data, "query")
        if refusal:
            return refusal
        query = (data.get("query") or "").strip()
        team_id = data.get("team_id")

        if not query:
            return Response(
                {"error": "query is required and must be non-empty."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_id = str(getattr(request.user, "id", "")) or data.get("user_id")
        if not user_id:
            return Response(
                {"error": "Could not determine user_id from the auth token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # `team_id` arrives in the request body and was never checked
        # against the caller. The ACL filter downstream then builds its
        # `team:<team_id>` sentinel FROM that same untrusted string, so
        # naming a foreign team matched that team's public Team Notes
        # chunks. Outsiders who legitimately hold something here — a
        # project guest, or someone a cross-team share admitted to one chat
        # or folder — pass, and are narrowed to their own reachable content
        # by the sentinel rule in `_build_filter`.
        if not participates_in_team(team_id, user_id):
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        entity_types = data.get("entity_types") or None
        if entity_types is not None and not isinstance(entity_types, list):
            return Response(
                {"error": "entity_types must be a list of strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Project scoping — a hard filter on `project_id`, so a request
        # naming projects gets ONLY those projects' content (Spotlight's
        # project filter). Cast to str because project ids are integers
        # in the app but keywords in the index; an int here would match
        # nothing. Note this is search-only: `/agent/ask/` has no
        # equivalent and must stay unscoped.
        project_ids = data.get("project_ids") or None
        if project_ids is not None and not isinstance(project_ids, list):
            return Response(
                {"error": "project_ids must be a list of strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if project_ids is not None:
            project_ids = [str(p) for p in project_ids]

        # Note tags (MIP-3277): only notes carrying one of these tag names. Names, any case.
        note_tags = data.get("note_tags") or None
        if note_tags is not None:
            if not isinstance(note_tags, list) or not all(isinstance(t, str) for t in note_tags):
                return Response(
                    {"error": "note_tags must be a list of tag names."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            limit = int(data.get("limit", 20))
        except (TypeError, ValueError):
            return Response(
                {"error": "limit must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The vector lane sends the words to an AI. Without the person's yes, the phone app
        # searches by the words alone (MIP-3489).
        use_vector = bool(data.get("use_vector", True)) and ai_consent.allows(request)

        # Optional relevance filters. Frontend can override the
        # backend defaults per call (e.g. set min_score_ratio=0 to
        # disable when an admin debug UI wants to see the long tail).
        min_score_ratio = data.get("min_score_ratio")
        min_score = data.get("min_score")
        extra_kwargs: dict = {}
        if min_score_ratio is not None:
            try:
                extra_kwargs["min_score_ratio"] = float(min_score_ratio)
            except (TypeError, ValueError):
                return Response(
                    {"error": "min_score_ratio must be a number."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if min_score is not None:
            try:
                extra_kwargs["min_score"] = float(min_score)
            except (TypeError, ValueError):
                return Response(
                    {"error": "min_score must be a number."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # One chat's messages, or one result per message (MIP-3747). Both are about messages.
        chat_id = data.get("chat_id")
        per_message = data.get("per_message") is True
        channel = None
        if chat_id is not None or per_message:
            if entity_types not in (None, ["chat"]):
                return Response(
                    {"error": 'entity_types must be ["chat"] with chat_id or per_message.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            entity_types = ["chat"]
        # The team whose index rows are searched: a chat shared by another team is filed there.
        searched_team = str(team_id)
        if chat_id is not None:
            channel = _chat_to_search(chat_id, str(team_id), user_id)
            if channel is None:
                return Response({"error": "Chat not found."}, status=status.HTTP_404_NOT_FOUND)
            searched_team = str(channel.team_id)

        # Cost meter — a plain search is a logical request of its own:
        # the query rewrite is a real LLM call and the query embedding
        # is real Vertex/OpenAI spend, and before this bind both landed
        # in `unattributed`. When `search()` runs INSIDE an ask (the
        # `search_kb` tool calls the same function) the bind is a no-op
        # and the spend stays grouped under the ask's request_id —
        # that's `metered_request`'s re-entrancy, not an accident.
        # MIP-2898: only so many searches at once, so the rest of the API keeps its threads.
        # MIP-3244: asked before the search, so a run that ends during it cannot leave an empty
        # answer that looks final.
        indexing = is_indexing(searched_team)
        with search_slot() as free:
            if not free:
                return _try_again("search_busy")
            try:
                # A soft-deleted project's tasks, comments and notes are not found (MIP-1621).
                gone = [str(p) for p in sorted(gone_project_ids(searched_team))] or None
                if per_message:
                    result = search_messages(
                        query=query,
                        team_id=searched_team,
                        user_id=user_id,
                        channel=channel,
                        limit=limit,
                        project_ids=project_ids,
                        exclude_project_ids=gone,
                        date_from=data.get("date_from"),
                        date_to=data.get("date_to"),
                    )
                else:
                    if channel is not None:
                        extra_kwargs["chat_ids"] = [str(channel.id)]
                    with metered_request(
                        surface="search",
                        user_id=user_id,
                        team_id=team_id,
                        open_on_first_spend=True,
                    ):
                        result = search(
                            query=query,
                            team_id=searched_team,
                            user_id=user_id,
                            entity_types=entity_types,
                            project_ids=project_ids,
                            note_tags=note_tags,
                            date_from=data.get("date_from"),
                            date_to=data.get("date_to"),
                            limit=limit,
                            use_vector=use_vector,
                            # Tier memory gate (UX tier model §6): unconditional, so
                            # a client-supplied entity_types can't opt into a lane
                            # the tier doesn't have. Permissive (empty) for every
                            # tier until the flip.
                            exclude_lanes=memory_exclude_lanes(user_id),
                            exclude_project_ids=gone,
                            **extra_kwargs,
                        )
            except SearchUnavailable:
                return _try_again("search_unavailable")
            # A collected answer is shown only to someone who can still read its sources
            # (MIP-3074). Inside the slot: it is database work of the same search.
            result["results"] = readable_hits(
                result.get("results") or [], team_id=searched_team, user_id=user_id
            )
        # MIP-1852: archived items stay found and ranked as before; the row says it is archived.
        mark_archived_hits(result.get("results") or [])
        if indexing:
            result["indexing"] = True
        return Response(result, status=status.HTTP_200_OK)
