"""A kept-alive HTTP session for calls to our own services (MIP-2731).

`requests.post` opens a new TCP connection for every call. A module that calls genos-sockets or
genos-collab holds one of these instead, so the connection is reused. The pool is shared by a
worker's threads.
"""

from http.cookiejar import DefaultCookiePolicy

import requests
from requests.adapters import HTTPAdapter

# At least as many as a worker's request threads, so none of them opens a connection to drop.
POOL_SIZE = 32


def new_session() -> requests.Session:
    session = requests.Session()
    # These calls authenticate per request: nothing a response sets is kept.
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    adapter = HTTPAdapter(pool_connections=2, pool_maxsize=POOL_SIZE)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session
