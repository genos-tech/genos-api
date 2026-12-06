import base64
import binascii
import copy
import ssl

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from opensearchpy import OpenSearch

_client = None


def _ssl_context(ca_cert_b64):
    """TLS context that checks the hostname and trusts `ca_cert_b64` alone.

    Empty means the system CAs. The node's certificate is signed by our own
    CA, so production passes it; trusting only that CA means no public CA can
    vouch for a host pretending to be the node.

    TLS 1.2 is the floor whatever the OpenSSL build's default is.
    """
    if not ca_cert_b64:
        context = ssl.create_default_context()
    else:
        try:
            pem = base64.b64decode(ca_cert_b64, validate=True).decode("ascii")
        except (binascii.Error, ValueError):
            raise ImproperlyConfigured("OPENSEARCH_CA_CERT is not valid base64.") from None
        try:
            context = ssl.create_default_context(cadata=pem)
        except ssl.SSLError:
            raise ImproperlyConfigured(
                "OPENSEARCH_CA_CERT is not a base64 PEM certificate."
            ) from None
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


# Connections kept per host. Comfortably above the widest fan-out in the code
# (a search with 3 rewrites + the original is 4 lanes of 2 queries).
_POOL_MAXSIZE = 10


def build_client_kwargs(cfg, *, debug):
    """The OpenSearch(...) arguments for `cfg` (settings.SEARCH_ENGINE).

    With DEBUG off it refuses anything but TLS plus a username and password:
    the index holds every tenant's searchable text, and on plain http the
    password would cross the network in the clear. Raised on first use, not
    at import, because the crons that never search don't set these.
    """
    use_ssl = cfg["OPENSEARCH_USE_SSL"]
    username = cfg.get("OPENSEARCH_USERNAME", "")
    password = cfg.get("OPENSEARCH_PASSWORD", "")
    if not debug:
        missing = [
            name
            for name, value in (
                ("OPENSEARCH_USE_SSL=true", use_ssl),
                ("OPENSEARCH_USERNAME", username),
                ("OPENSEARCH_PASSWORD", password),
            )
            if not value
        ]
        if missing:
            raise ImproperlyConfigured(
                "OpenSearch needs " + ", ".join(missing) + " with DJANGO_DEBUG=false "
                "(see RAILWAY_DEPLOY.md §4.4)."
            )
    if (username or password) and not use_ssl:
        raise ImproperlyConfigured(
            "OPENSEARCH_USERNAME/PASSWORD are set but OPENSEARCH_USE_SSL is not: "
            "the password would be sent in the clear."
        )

    kwargs = {
        "hosts": [{"host": cfg["OPENSEARCH_HOST"], "port": cfg["OPENSEARCH_PORT"]}],
        "http_compress": True,
        "use_ssl": use_ssl,
        # The client is one shared singleton. opensearch-py's urllib3 pool
        # holds ONE connection by default, so any second request in flight
        # (an agent search runs its query variants side by side, and a gunicorn
        # worker serves threads) opened a fresh TLS connection and threw it away
        # ("Connection pool is full, discarding connection").
        # MIP-2898: room for every search slot's calls side by side.
        "pool_maxsize": max(_POOL_MAXSIZE, 4 * int(cfg.get("SEARCH_MAX_CONCURRENT") or 0)),
    }
    if use_ssl:
        kwargs["ssl_context"] = _ssl_context(cfg.get("OPENSEARCH_CA_CERT", ""))
    if username or password:
        kwargs["http_auth"] = (username, password)
    return kwargs


def get_client():
    """Singleton OpenSearch client built from Django settings."""
    global _client
    if _client is not None:
        return _client

    _client = OpenSearch(**build_client_kwargs(settings.SEARCH_ENGINE, debug=settings.DEBUG))
    return _client


class _DeadlineClient:
    """A read-only view of the shared client whose `search` and `msearch` give up after `seconds`.

    MIP-2730: opensearch-py's default is 10 s per call. Everything else passes straight through,
    so a caller that holds this keeps using it like the client. It is only for the request path:
    indexing and maintenance take `get_client()` and keep the default.
    """

    def __init__(self, client, seconds: float):
        self._client = client
        self._seconds = seconds

    def search(self, *args, **kwargs):
        kwargs.setdefault("request_timeout", self._seconds)
        return self._client.search(*args, **kwargs)

    def msearch(self, *args, **kwargs):
        kwargs.setdefault("request_timeout", self._seconds)
        return self._client.msearch(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


def _without_retries(client):
    """`client` over the same connections, making one attempt per call.

    The transport retries a refused, reset or 502/503/504 call up to three times, each with the
    full timeout again, so no deadline would hold (MIP-2898).
    """
    view = copy.copy(client)
    view.transport = copy.copy(client.transport)
    view.transport.max_retries = 0
    return view


def with_query_timeout(client, *, for_agent: bool):
    """`client` limited to the request-path timeout (typeahead or agent). Anything that is not a
    real OpenSearch client (a test double) is returned as it is."""
    if not isinstance(client, OpenSearch):
        return client
    key = "OPENSEARCH_AGENT_TIMEOUT_S" if for_agent else "OPENSEARCH_QUERY_TIMEOUT_S"
    seconds = settings.SEARCH_ENGINE.get(key)
    if not seconds or seconds <= 0:
        return client
    return _DeadlineClient(_without_retries(client), seconds)


def get_index_alias():
    return settings.SEARCH_ENGINE["OPENSEARCH_ALIAS"]


def get_physical_index():
    return settings.SEARCH_ENGINE["OPENSEARCH_INDEX"]
