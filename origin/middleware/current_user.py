"""Thread-local current-user middleware.

Django signals run inside `Model.save()` and `Model.delete()`, where the
HTTP `request` object isn't accessible. To record "who did this" against
each `TaskActivity` row we stash the active `request` in a thread-local
and lazily resolve `request.user` from it inside the signal — by that
point DRF's `dispatch()` has already populated `request.user` from the
Bearer token, so token-authenticated calls are attributed correctly.

Signal handlers in `origin/signals/task_signals.py` read the actor via
`get_current_user()`. Code that bypasses Django middleware entirely
(SocketIO handlers reaching ORM directly, management commands) can opt
in by calling `set_current_user(user)` and clearing it in `finally`.
"""

import threading
from contextlib import contextmanager

_state = threading.local()


def get_current_user():
    """Return the acting user for the active thread, or None.

    Resolution order:
      1. An explicitly-set user (`set_current_user`) — used by code paths
         that don't run through WSGI (SocketIO handlers reaching ORM).
      2. `request.user` from the active HTTP request, but only after
         DRF has authenticated it. AnonymousUser → None so we never
         attribute audit rows to "no one".
    """

    explicit = getattr(_state, "user", None)
    if explicit is not None and getattr(explicit, "is_authenticated", False):
        return explicit

    request = getattr(_state, "request", None)
    if request is None:
        return None
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user


def get_current_source():
    """Return how the active thread's writes reached Genos, as a dict for
    `TaskActivity.metadata["via"]`, or None when unknown (a webhook, a
    management command, the derived-status sync outside a request).

      * `{"kind": "agent"}`   — the in-app Spotlight agent, acting for the
        user after they approved the write (`set_current_user(..., via=)`);
      * `{"kind": "api_key", "key_id", "key_name", "key_prefix"}` — a
        public-API or MCP call. DRF puts the `ApiKey` on `request.auth`
        (and mirrors it onto the Django request we hold), read lazily for
        the same reason `request.user` is;
      * `{"kind": "app"}`     — a signed-in session/JWT request;
      * `{"kind": "app", "undo_of": {"run_id", "step"}}` — the person's own click
        on Undo for an approved agent write (`via_override`, `agent/undo_apply.py`).
    """
    explicit = getattr(_state, "via", None)
    if explicit is not None:
        return explicit
    if get_current_user() is None:
        return None
    from origin.views.public.credentials import credential_of  # noqa: PLC0415

    credential = credential_of(getattr(_state, "request", None))
    if credential is not None:
        # An API key says `api_key` as ever; another kind of credential (MIP-1078) says
        # its own, and the history tool decides what the in-app model is shown of it.
        return credential.via()
    return {"kind": "app"}


def get_current_run_id():
    """The agent-call-log run id of the MCP call in progress, or None (log off, not an MCP call)."""
    return getattr(_state, "run_id", None)


def set_current_run_id(run_id):
    """Pin the MCP call's run id (`services.agent_calls._run_id`) for the writes it makes.
    Cleared with the request by `clear_current_user`."""
    _state.run_id = run_id


def get_current_run_scope():
    """Whose session the pinned run id belongs to: `(credential_kind, credential_id, client,
    by_conversation)` of the MCP call in progress, or None (MIP-3293)."""
    return getattr(_state, "run_scope", None)


def set_current_run_scope(scope):
    """Pin the MCP call's run scope next to its run id. Cleared with the request."""
    _state.run_scope = scope


def set_current_user(user, via=None):
    """Manually set the current user (and, optionally, the `via` source
    `get_current_source` reports). Pair with `clear_current_user()` in a
    try/finally; useful for SocketIO handlers that touch the ORM outside
    of an HTTP request, and for the agent's worker thread — a thread
    started from a request does NOT see that request's thread-local."""
    _state.user = user
    _state.via = via


@contextmanager
def via_override(via):
    """Report `via` as how every write in the block arrived (`get_current_source`),
    then put back what was reported before.

    For a request that is the app, doing something the app does not do on its
    own: undoing an agent's write (`{"kind": "app", "undo_of": {...}}`), so the
    history can tell it from a plain edit by the same person. Only the source is
    touched. The acting user still resolves from the request, and the request is
    left in place (`clear_current_user` would drop it, and the signals still need
    it for whatever the handler does next).
    """
    had = hasattr(_state, "via")
    prior = getattr(_state, "via", None)
    _state.via = via
    try:
        yield
    finally:
        if had:
            _state.via = prior
        elif hasattr(_state, "via"):
            del _state.via


@contextmanager
def acting_as(user, via):
    """Write as `user`, reported as `via`, for the block; then put back what was there.

    For work done in somebody else's name from inside a request or a worker (an automation
    rule running as its owner): `set_current_user` / `clear_current_user` would lose the
    request's own identity.
    """
    had = {attr: getattr(_state, attr) for attr in ("user", "via") if hasattr(_state, attr)}
    _state.user = user
    _state.via = via
    try:
        yield
    finally:
        for attr in ("user", "via"):
            if attr in had:
                setattr(_state, attr, had[attr])
            elif hasattr(_state, attr):
                delattr(_state, attr)


def clear_current_user():
    """Drop the explicit user/source and cached request from this thread."""
    for attr in ("user", "via", "request", "run_id", "run_scope"):
        if hasattr(_state, attr):
            delattr(_state, attr)


class CurrentUserMiddleware:
    """WSGI middleware that pins the active `HttpRequest` to the
    thread-local for the lifetime of the request, then clears it.

    We deliberately stash the request rather than `request.user` —
    DRF's authentication runs inside the view's `dispatch()` (after
    middleware), so reading `request.user` here would give us
    `AnonymousUser` for Bearer-token traffic. Reading it lazily inside
    the signal sees the authenticated user.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            _state.request = request
            return self.get_response(request)
        finally:
            clear_current_user()
