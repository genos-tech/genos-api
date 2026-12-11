"""Gunicorn hooks: freeze the boot-time heap, and put the `--max-requests` recycle off while a
long request runs (MIP-2900).

A retiring gthread worker takes no new request and gives the ones in flight only the
graceful timeout, so an answer still streaming at that moment may not finish.

So when the recycle is due and a long request is running, move the limit a little further
on, and look again at the next request. Both caps below are hard: the limit exists to bound
memory, so a steady supply of long requests must not switch it off.

Loaded with `--config python:apis.gunicorn_conf`. Runs outside Django: import nothing from
the app here. The other settings stay on the command line in the Dockerfile.
"""

import gc
import threading
import time

# Answers streamed to the browser: long from their first second, so one that has only just
# started counts too. Any other request counts once it has run for LONG_AFTER_S.
STREAM_PATHS = frozenset({"/api/v2/agent/ask/", "/api/v2/agent/decide/"})
LONG_AFTER_S = 10.0

# The longest one stretch of waiting lasts, and the most requests one worker ever serves
# beyond its own limit. At the Dockerfile's pessimistic 0.3 MB a request, a worker at its
# largest limit (400 + 600) holds about 450 MB of the service's 1 GB. A much smaller number
# would run out within a minute in a burst of traffic, and cut the answer after all.
MAX_DEFER_S = 300.0
MAX_EXTRA_REQUESTS = 600

_lock = threading.Lock()
_running = {}  # thread id -> (started, is_stream)
_first_limit = None  # the worker's own limit, before it was first moved
_waiting_since = None


def _has_long_request(now):
    return any(stream or now - started >= LONG_AFTER_S for started, stream in _running.values())


def when_ready(server):
    """Runs once in the master, after `--preload` has loaded the app and before any fork.

    Everything imported at boot (about 270,000 objects: Django, the libraries, every view) lives as
    long as the process, yet each full garbage collection walked all of it, during some request.
    Freezing takes those objects out of the collector's view; what requests allocate is still
    collected as before. Every worker, the recycled ones too, is a fork that inherits this.
    """
    gc.collect()
    gc.freeze()
    server.log.info("Boot heap frozen: %d objects.", gc.get_freeze_count())


def pre_request(worker, req):
    """Runs on the request's thread, before gunicorn counts it against the limit."""
    global _first_limit, _waiting_since
    now = time.monotonic()
    with _lock:
        _running[threading.get_ident()] = (now, req.path in STREAM_PATHS)
        # Other threads can be between this hook and the count, so "due" is a little early.
        margin = worker.cfg.threads + 1
        if not worker.alive or worker.nr + margin < worker.max_requests:
            return
        if not _has_long_request(now):
            _waiting_since = None
            return
        if _first_limit is None:
            _first_limit = worker.max_requests
        if _waiting_since is None:
            _waiting_since = now
            worker.log.info("Recycle put off: a long request is running.")
        new_limit = worker.nr + margin + 1
        if now - _waiting_since < MAX_DEFER_S and new_limit - _first_limit <= MAX_EXTRA_REQUESTS:
            worker.max_requests = new_limit


def post_request(worker, req, environ, resp):
    """Runs after the whole response has been written, streamed ones included."""
    with _lock:
        _running.pop(threading.get_ident(), None)
