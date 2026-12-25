"""The GitHub App in a test: an installation linked to a team, and a signed delivery from it.

`link_app_repo` makes the rows an install leaves behind (the installation, its repositories, the
team link), which are what says which teams a repository's events may write into. `post_app_event`
posts one delivery to the App's endpoint the way GitHub does. Each call uses a delivery id of its
own unless one is given: the endpoint answers a repeated id `duplicate` and writes nothing.

Wrap the test in `override_settings(**APP_SETTINGS)`: the App is off in the test settings.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

from origin.models.common.github_app_models import (
    GithubAppInstallation,
    GithubAppInstallationRepository,
    GithubAppInstallationTeam,
)

APP_SECRET = "app-webhook-secret-NOT-the-legacy-one"
APP_WEBHOOK_URL = "/api/v2/github/app/webhook/"

APP_SETTINGS = dict(
    GITHUB_APP_ENABLED=True,
    GITHUB_APP_ID="4242",
    GITHUB_APP_CLIENT_ID="Iv1.appclient",
    GITHUB_APP_WEBHOOK_SECRET=APP_SECRET,
)

_FIRST_INSTALLATION_ID = 7_880_001


def link_app_repo(team, full_name: str, *, linked_by=None) -> GithubAppInstallation:
    """The App installed on `full_name`'s owner, listing that repository, linked to `team`.
    Called again for the same owner it adds the repository (and the team) to that installation."""
    owner, _, _name = full_name.partition("/")
    installation = GithubAppInstallation.objects.filter(account_login__iexact=owner).first()
    if installation is None:
        installation = GithubAppInstallation.objects.create(
            installation_id=_FIRST_INSTALLATION_ID + GithubAppInstallation.objects.count(),
            account_login=owner,
            account_type="Organization",
            repository_selection="selected",
        )
    GithubAppInstallationRepository.objects.get_or_create(
        installation=installation, full_name=full_name.lower()
    )
    GithubAppInstallationTeam.objects.get_or_create(
        installation=installation, team=team, defaults={"linked_by": linked_by}
    )
    return installation


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def post_app_event(client, event: str, payload: dict, *, delivery: str | None = None):
    """One signed delivery. `installation.id` is the installation of the payload's `repository`
    owner (GitHub sends it), or an unknown one when the App is not installed there."""
    if "installation" not in payload:
        owner = ((payload.get("repository") or {}).get("full_name") or "").partition("/")[0]
        row = GithubAppInstallation.objects.filter(account_login__iexact=owner).first()
        payload = {**payload, "installation": {"id": row.installation_id if row else 999_999}}
    body = json.dumps(payload).encode()
    return client.post(
        APP_WEBHOOK_URL,
        data=body,
        content_type="application/json",
        HTTP_X_HUB_SIGNATURE_256=sign(body),
        HTTP_X_GITHUB_EVENT=event,
        HTTP_X_GITHUB_DELIVERY=delivery or str(uuid.uuid4()),
    )
