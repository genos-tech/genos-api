"""Authorization probe for the Hocuspocus collab server.

`genos-collab` holds Yjs documents keyed by an opaque `documentName` and,
before this endpoint, decided for itself what each name meant: it parsed
the `my-note:` / `task-note:` / `chat-note:` prefixes in JavaScript,
mapped them to Django's numeric note-type constants by hand, and let
**every other prefix through unauthenticated** — including `task-body:`,
which is a real document the client opens for every task. Any valid JWT
could therefore read and write the body of any task in any project.

Two problems, one cause: the document-name grammar lived in a second
repo, and anything the grammar didn't recognise defaulted to allow.

This endpoint moves both halves to the side that owns the ACL. Collab
now asks one question — *"may this user open this document name?"* — and
gets 200 or 403. Adding a new collaborative surface means teaching Django
about a prefix, not editing two repos and hoping they agree. Unknown
prefixes are **denied**, so the default flipped from allow to deny.

Deploy order matters: this endpoint must be live before the collab change
that calls it, or every document load fails closed.
"""

import logging

from rest_framework import status
from rest_framework.response import Response

from origin.models.task.task_models import TaskMaster
from origin.services import html_notes
from origin.services.archive import (
    archived_chat_note_response,
    archived_task_note_response,
    archived_task_response,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    ROLE_VIEWER,
    get_effective_role,
    note_exists,
)
from origin.views.utils.scope_guards import can_access_task

logger = logging.getLogger(__name__)

# One re-check batch names at most this many documents (genos-collab sends more in chunks).
MAX_BATCH_DOCUMENTS = 100

# The document-name grammar, in the one place that can enforce it.
# Mirrors the prefixes genos-collab's editors use; see
# `frontend/src/components/editors/bn*Editor.tsx`.
_NOTE_PREFIXES = {
    "my-note": NOTE_TYPE_PERSONAL,
    "task-note": NOTE_TYPE_TASK,
    "chat-note": NOTE_TYPE_CHAT,
}
_TASK_BODY_PREFIX = "task-body"


def parse_document_name(document_name):
    """`"task-note:12"` -> `("task-note", 12)`; `None` if malformed.

    Deliberately strict: the id must be a positive integer in its ONE
    canonical spelling, because every surface behind this grammar is keyed
    by one. A name we cannot parse is refused rather than passed through.

    genos-collab keys the Yjs document by the raw name, so a spelling that
    Python's `int()` forgives (`+1`, ` 1`, `015`, `1_0`, fullwidth or
    Arabic-Indic digits) would be one more `yjs_documents` row for the same
    note, stepping around anything keyed by the canonical name: per-document
    caps, the forget/purge paths and the orphan sweep (MIP-2299). Only ASCII
    digits, no sign, no spaces, no leading zero are accepted.
    """
    if not document_name or not isinstance(document_name, str):
        return None
    prefix, sep, raw_id = document_name.partition(":")
    if not sep:
        return None
    # `isdecimal()` alone accepts other scripts' digits, hence the ASCII check; the round trip
    # through `str(int())` then rejects a leading zero (and `0` itself fails the `> 0` below).
    if not (raw_id.isascii() and raw_id.isdecimal()):
        return None
    entity_id = int(raw_id)
    if entity_id <= 0 or raw_id != str(entity_id):
        return None
    return prefix, entity_id


def _archived_note(note_type, note_id) -> bool:
    """True when the note's project (or chat) is archived (MIP-1938). Personal notes never are."""
    if note_type == NOTE_TYPE_TASK:
        return archived_task_note_response(note_id) is not None
    if note_type == NOTE_TYPE_CHAT:
        return archived_chat_note_response(note_id) is not None
    return False


def _archived_answer() -> Response:
    """Read-only for everyone who may open it: the Viewer role, plus `archived` so genos-collab also
    refuses the comments a viewer may normally add. Reads keep working (200). genos-collab re-asks
    every minute, so an open editor follows an archive or a restore without reconnecting.

    The same answer for a person who holds the item only through another team's View only share
    (MIP-2571): the `archived_*_response` guards below refuse them too."""
    return Response({"role_id": ROLE_VIEWER, "archived": True}, status=status.HTTP_200_OK)


def _is_html_note(note_type, note_id) -> bool:
    return html_notes.body_format_of(note_type, note_id) == html_notes.BODY_FORMAT_HTML


def _html_answer() -> Response:
    """An HTML note's body is a placeholder made from its page (MIP-2218): the editor must not
    persist a Yjs update into it, comments included (their anchors would be lost at the next page
    replace). Same shape as an archived document, which genos-collab already holds read-only for
    everyone, so no collab change is needed; `html_note` says why."""
    return Response(
        {"role_id": ROLE_VIEWER, "archived": True, "html_note": True},
        status=status.HTTP_200_OK,
    )


class CollabAccessCheckView(AuthenticatedAPIView):
    """`POST {"document_name": "task-note:12"}` -> 200 / 403 / 404.

    JWT auth already establishes who is asking; a `user_id` in the body
    would be a claim, so none is accepted (same rule as
    `NoteRoleCheckView`).
    """

    def post(self, request):
        return self._check(request.user.id, request.data.get("document_name"))

    def _check(self, user_id, document_name) -> Response:
        """The verdict on one document: the only place it is decided, single or batched."""
        parsed = parse_document_name(document_name)
        if parsed is None:
            return Response(
                {"error": "document_name must look like '<prefix>:<id>'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        prefix, entity_id = parsed

        if prefix in _NOTE_PREFIXES:
            return self._check_note(user_id, _NOTE_PREFIXES[prefix], entity_id)
        if prefix == _TASK_BODY_PREFIX:
            return self._check_task_body(user_id, entity_id)

        # Default deny. This is the branch that used to be "allow".
        logger.warning("collab access check: unknown document prefix %r", prefix)
        return Response(
            {"error": "Unknown document type."},
            status=status.HTTP_403_FORBIDDEN,
        )

    @staticmethod
    def _check_note(user_id, note_type, note_id):
        # A document the caller cannot open answers as one that does not exist (MIP-1497):
        # genos-collab refuses 400/403/404 the same way, so only the probe could tell them apart.
        role = (
            get_effective_role(user_id, note_type, note_id)
            if note_exists(note_type, note_id)
            else None
        )
        if role is None:
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if _archived_note(note_type, note_id):
            return _archived_answer()
        if _is_html_note(note_type, note_id):
            return _html_answer()
        return Response({"role_id": role}, status=status.HTTP_200_OK)

    @staticmethod
    def _check_task_body(user_id, task_id):
        """A task body is readable by the same people as the task itself
        — `can_access_task`, which is also what the task REST endpoints
        gate on, so the editor and the API can never disagree about who
        may open a given task."""
        if not TaskMaster.objects.filter(
            task_id=task_id, is_deleted=False
        ).exists() or not can_access_task(task_id, user_id):
            # One answer for "no such task" and "not yours" (MIP-1497).
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if archived_task_response(task_id) is not None:
            return _archived_answer()
        return Response({"role_id": None}, status=status.HTTP_200_OK)


class CollabAccessCheckBatchView(CollabAccessCheckView):
    """`POST {"document_names": [...]}` -> 200 `{"results": {name: {"status", "body"}}}` (MIP-2735).

    genos-collab's periodic re-check asked once per open document; this asks about all of one
    token's documents in one request. Each entry is exactly what the single check answers for
    that name, for the same JWT user, computed now (nothing is cached), so a revocation is seen
    as fast as before.
    """

    def post(self, request):
        names = request.data.get("document_names")
        if (
            not isinstance(names, list)
            or not 0 < len(names) <= MAX_BATCH_DOCUMENTS
            or not all(isinstance(name, str) for name in names)
        ):
            return Response(
                {"error": f"document_names must be a list of 1 to {MAX_BATCH_DOCUMENTS} strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        results = {}
        for name in dict.fromkeys(names):
            answer = self._check(request.user.id, name)
            results[name] = {"status": answer.status_code, "body": answer.data}
        return Response({"results": results}, status=status.HTTP_200_OK)
