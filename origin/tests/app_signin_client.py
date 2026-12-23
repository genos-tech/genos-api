"""A Genos app and a browser, played by a script, and a stand-in for Google (MIP-3495).

`AppClient` does what a phone or desktop app has to do: make the secret and the state, build the
start address, check the address that comes back, swap the code. It works over real HTTP
(`requests`), so `test_app_signin_end_to_end.py` runs it against a live test server, and it is
the example to copy for the apps' own code. Nothing here talks to a real provider.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import requests

DESKTOP = {"client_id": "desktop", "redirect_uri": "dev.genosai.desktop:/oauth"}
PHONE = {"client_id": "phone", "redirect_uri": "dev.genosai.app:/oauth"}


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Attempt:
    """One press of "Continue with Google" in an app: what the app keeps, and what it sends."""

    def __init__(self, app=None):
        self.app = dict(app or DESKTOP)
        self.verifier = b64url(secrets.token_bytes(32))
        self.state = b64url(secrets.token_bytes(24))

    @property
    def challenge(self) -> str:
        return b64url(hashlib.sha256(self.verifier.encode()).digest())

    def start_params(self, **extra) -> dict:
        return {
            **self.app,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
            "state": self.state,
            **extra,
        }

    def read_return(self, url: str) -> dict:
        """What the app does with the address the system hands it: it must be its own address and
        its own state, or the app ignores it."""
        address, _, query = url.partition("?")
        params = {k: v[0] for k, v in parse_qs(query).items()}
        if address != self.app["redirect_uri"] or params.pop("state", None) != self.state:
            raise ValueError("not an answer to this sign-in")
        return params

    def exchange_body(self, code: str) -> dict:
        return {**self.app, "code": code, "code_verifier": self.verifier}


class AppClient:
    """An app with its own cookie jar, separate from the browser's."""

    def __init__(self, api: str, origin: str):
        self.api = api
        self.http = requests.Session()
        self.origin = origin

    def start_url(self, attempt: Attempt, provider="google", **extra) -> str:
        query = urlencode(attempt.start_params(**extra))
        return f"{self.api}/api/v2/oauth/app/{provider}/start/?{query}"

    def exchange(self, attempt: Attempt, code: str):
        return self.http.post(
            f"{self.api}/api/v2/oauth/app/exchange/",
            json=attempt.exchange_body(code),
            headers={"Origin": self.origin},
            timeout=10,
        )

    def connect_url(self, attempt: Attempt, access: str, provider="google", **extra):
        return self.http.post(
            f"{self.api}/api/v2/oauth/app/{provider}/connect/",
            json=attempt.start_params(**extra),
            headers={"Authorization": f"Bearer {access}"},
            timeout=10,
        )

    def finish_connect(self, attempt: Attempt, code: str, access: str):
        return self.http.post(
            f"{self.api}/api/v2/oauth/app/connect/finish/",
            json=attempt.exchange_body(code),
            headers={"Authorization": f"Bearer {access}"},
            timeout=10,
        )


class Browser:
    """The normal browser: follows redirects until our page, then presses a button."""

    def __init__(self, api: str, frontend: str):
        self.api = api
        self.frontend = frontend
        self.http = requests.Session()

    def open(self, url: str) -> str:
        """Follow redirects; stop at the frontend, whose pages are not served here."""
        for _ in range(10):
            response = self.http.get(url, allow_redirects=False, timeout=10)
            if response.status_code not in (301, 302):
                raise AssertionError(f"{urlparse(url).path} answered {response.status_code}")
            url = response.headers["Location"]
            if url.startswith(self.frontend):
                return url
        raise AssertionError("too many redirects")

    def pending(self):
        return self.http.get(
            f"{self.api}/api/v2/oauth/app/pending/", headers={"Origin": self.frontend}, timeout=10
        )

    def decide(self, request_id: str, *, allow: bool):
        return self.http.post(
            f"{self.api}/api/v2/oauth/app/decision/",
            json={"id": request_id, "allow": allow},
            headers={"Origin": self.frontend},
            timeout=10,
        )


class StandInGoogle:
    """The three addresses of Google that the flow uses. The authorize page signs in the person in
    `self.person` at once. A code works once, as Google's do."""

    def __init__(self):
        self.person = {
            "sub": "g-1",
            "email": "person@example.com",
            "email_verified": True,
            "name": "Person",
        }
        self.codes: dict[str, dict] = {}
        self.exchanges = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                if url.path == "/auth":
                    code = secrets.token_urlsafe(16)
                    provider.codes[code] = dict(provider.person)
                    back = urlencode({"code": code, "state": query["state"]})
                    self.send_response(302)
                    self.send_header("Location", f"{query['redirect_uri']}?{back}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif url.path == "/userinfo":
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    self._json(200, json.loads(base64.urlsafe_b64decode(token)))
                else:
                    self._json(404, {})

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode()).items()}
                person = provider.codes.pop(form.get("code"), None)
                if person is None:
                    self._json(400, {"error": "invalid_grant"})
                    return
                provider.exchanges += 1
                token = base64.urlsafe_b64encode(json.dumps(person).encode()).decode()
                self._json(
                    200,
                    {
                        "access_token": token,
                        "refresh_token": "stand-in-refresh",
                        "expires_in": 3600,
                        "scope": "openid email",
                    },
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
