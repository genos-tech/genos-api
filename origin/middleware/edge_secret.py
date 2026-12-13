"""Require that a request came through the edge proxy (MIP-3088). OFF unless configured.

The edge (Cloudflare) sets `X-Genos-Edge-Secret` on every request it forwards to the API,
overwriting whatever the caller sent; the value is the one in `EDGE_SHARED_SECRET`.

* `EDGE_SHARED_SECRET` unset (the default): this middleware does nothing.
* Secret set, `EDGE_ENFORCE` off: nothing is refused. Each answer says in `X-Genos-Edge`
  whether the request carried the value (`ok` or `missing`), so the edge rule can be checked
  with `curl -I` before anything depends on it. Each one without it is logged as
  `edge.missing`, so a caller that would be refused shows up first.
* Secret set and `EDGE_ENFORCE=1`: a request without the value is answered 403 and logged as
  `edge.refused`. Neither line carries the value, a path or an address.

Two requests never need the value:

* the liveness probe (`/api/v2/health/`), which Railway's deploy healthcheck calls directly;
* a call over Railway's private network: its Host is a `*.railway.internal` name AND it has
  no `X-Forwarded-For`, which the public edge always adds. Both must hold.

`EDGE_SHARED_SECRET` takes a comma-separated list, so the value can be changed with no
refused request: add the new one, change the edge rule, then drop the old one.
"""

from __future__ import annotations

import hmac
import logging

from django.conf import settings
from django.http import JsonResponse

META_KEY = "HTTP_X_GENOS_EDGE_SECRET"
STATUS_HEADER = "X-Genos-Edge"
LIVENESS_PATH = "/api/v2/health/"

logger = logging.getLogger("origin.edge")


def _matches(presented: str, accepted: list[str]) -> bool:
    value = presented.encode("utf-8", "replace")
    found = False
    # No early exit: the time taken does not say which entry matched.
    for secret in accepted:
        found = hmac.compare_digest(value, secret.encode("utf-8")) or found
    return found


def _log(event: str, request) -> None:
    # The route pattern, never the path: some paths carry a token.
    match = getattr(request, "resolver_match", None)
    logger.warning(
        "%s method=%s route=%s host=%r",
        event,
        request.method,
        getattr(match, "route", None) or "unresolved",
        request.META.get("HTTP_HOST", "")[:100],
    )


def _is_private_network(meta) -> bool:
    if "HTTP_X_FORWARDED_FOR" in meta:
        return False
    host = meta.get("HTTP_HOST", "").rsplit(":", 1)[0].lower()
    return host.endswith(".railway.internal")


class EdgeSecretMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Taken out of the request even while the check is off (the edge rule can be live
        # before the variable is), so nothing further down can record it.
        presented = request.META.pop(META_KEY, "")
        accepted = settings.EDGE_SHARED_SECRETS
        if not accepted:
            return self.get_response(request)
        ok = _matches(presented, accepted)
        exempt = request.path == LIVENESS_PATH or _is_private_network(request.META)
        if settings.EDGE_ENFORCE:
            if not ok and not exempt:
                _log("edge.refused", request)
                return JsonResponse(
                    {"detail": "This address does not accept requests.", "code": "edge_required"},
                    status=403,
                )
            return self.get_response(request)
        response = self.get_response(request)
        response[STATUS_HEADER] = "ok" if ok else "missing"
        if not ok and not exempt:
            _log("edge.missing", request)
        return response
