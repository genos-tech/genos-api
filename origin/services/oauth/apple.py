"""Sign in with Apple in a browser (MIP-3967): the way into an account made in the phone app.

It opens an account that already signs in with Apple and makes none. No scope is asked for, so
Apple sends the browser back with an ordinary redirect (`response_mode=query`); with a name or an
address it would post a form from its own site, which carries none of our cookies. The person is
read from Apple's identity token, so there is no profile to fetch and no token to keep.

A person with no account yet leaves a permission at Apple all the same. It is ended before they
are told so (`end_unused_grant`, MIP-4042): Apple gives a name and an address when a person first
agrees, so with this one standing their sign-up in the phone app could come without them.

The phone app does not come through here (`views/common/app_apple_views.py`).
"""

from urllib.parse import urlencode

from origin.services import apple_signin

from .base import FlowIntent, OAuthProvider, ProviderProfile, TokenResponse


class AppleOAuthProvider(OAuthProvider):
    name = "apple"
    creates_accounts = False
    connects = False
    needs_address = True

    @property
    def supports_refresh(self) -> bool:
        return False

    def authorize_url(self, *, state: str, intent: FlowIntent, redirect_uri: str) -> str:
        params = {
            "client_id": apple_signin.WEB_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "response_mode": "query",
            "state": state,
            "nonce": apple_signin.web_nonce(state),
        }
        return f"{apple_signin.AUTHORIZE_URL}?{urlencode(params)}"

    def sign_in(
        self, *, code: str, redirect_uri: str, state: str
    ) -> tuple[TokenResponse, ProviderProfile]:
        claims, tokens = apple_signin.web_verify(code=code, redirect_uri=redirect_uri, state=state)
        email = claims.get("email")
        expires_in = tokens.get("expires_in")
        return (
            TokenResponse(
                access_token=tokens["access_token"],
                refresh_token=tokens["refresh_token"],
                expires_in_seconds=expires_in if isinstance(expires_in, int) else None,
                granted_scopes=[],
            ),
            ProviderProfile(
                provider_user_id=claims["sub"],
                email=email if isinstance(email, str) and email else None,
                display_name=None,
                email_verified=apple_signin.is_true(claims.get("email_verified")),
            ),
        )

    def end_unused_grant(self, *, profile: ProviderProfile, tokens: TokenResponse) -> None:
        apple_signin.end_unused_grant(
            sub=profile.provider_user_id,
            refresh_token=tokens.refresh_token,
            client_id=apple_signin.WEB_CLIENT_ID,
        )

    def exchange_code(self, *, code: str, redirect_uri: str) -> TokenResponse:
        raise NotImplementedError("Apple's code is read with its state: `sign_in`")

    def fetch_profile(self, *, access_token: str) -> ProviderProfile:
        raise NotImplementedError("Apple has no profile address: `sign_in`")

    def refresh(self, *, refresh_token: str) -> TokenResponse:
        raise NotImplementedError("No Apple token is used after sign-in")
