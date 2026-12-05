"""Dual-algorithm JWT backend: HS256 today, RS256 behind a switch (MIP-2243).

Why. `JWT_SECRET_KEY` is a shared HMAC secret, so genos-collab, which only has
to VERIFY a token, could also FORGE a session for any user. With RS256 the api
signs with a private key it alone holds and verifiers get the public key.

Nothing changes until a switch is set (the rollout is in
operations/AUTH_SECURITY_PLAN.md §3.3 and the PR body):

* SIGNING is `JWT_SIGNING_ALGORITHM` (default `HS256`: the old behaviour, byte
  for byte). `RS256` needs `JWT_PRIVATE_KEY`.
* VERIFYING picks the key from the token's own `alg` header, then requires
  exactly that one algorithm: `HS256` is checked with the shared secret only
  while `JWT_ACCEPT_HS256` is on (default on); `RS256` is checked with the
  public key only when one is configured. Any other `alg` (`none`, `HS512`, a
  public key used as an HMAC secret) is refused. The key is never chosen by the
  attacker: the algorithm list handed to PyJWT has one entry, and the HMAC key
  is never the public key.
* Rotating the RS256 pair signs nobody out (MIP-2687): `JWT_EXTRA_PUBLIC_KEYS` holds
  more public keys that only VERIFY. A token is tried against each, RS256 only.
* PEM text is parsed ONCE, when the backend is built (MIP-2772). PyJWT given a PEM string
  reloads it on every call, and loading a 3072-bit RSA private key runs a consistency
  check of about 77 ms of CPU per signature. The environment is read at boot, so a rotated
  variable arrives with a new process and a new backend.
* When the transition window ends, `JWT_ACCEPT_HS256=false` makes every HS256
  token invalid, including one forged by a holder of the old secret.

Installed in `OriginConfig.ready()` by replacing simplejwt's module-level
backend (simplejwt 5.x has no `TOKEN_BACKEND_CLASS` setting any more).
"""

from __future__ import annotations

import re
from typing import Any

import jwt
from django.core.exceptions import ImproperlyConfigured
from rest_framework_simplejwt.backends import TokenBackend
from rest_framework_simplejwt.exceptions import TokenBackendError

HS256 = "HS256"
RS256 = "RS256"
SIGNING_ALGORITHMS = (HS256, RS256)


def _normalize_pem(value: str) -> str:
    """Railway variables are often one line with literal `\\n`: accept both."""
    return (value or "").replace("\\n", "\n").strip()


_PEM_BLOCK = re.compile(r"-----BEGIN PUBLIC KEY-----.+?-----END PUBLIC KEY-----", re.DOTALL)


def parse_public_keys(value: str) -> list[str]:
    """The PEM public keys in one variable, one after the other. A block that is not a
    public key stops the boot: a silently ignored key would sign people out later."""
    text = _normalize_pem(value)
    if not text:
        return []
    blocks = _PEM_BLOCK.findall(text)
    if not blocks or _PEM_BLOCK.sub("", text).strip(" \n\r\t,"):
        raise ImproperlyConfigured("JWT_EXTRA_PUBLIC_KEYS must hold PEM public keys only.")
    for block in blocks:
        _load_public_key(block, "JWT_EXTRA_PUBLIC_KEYS")
    return blocks


def _load_private_key(pem: str):
    """The loaded RSA private key. The error never carries the PEM (it is the secret)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError):
        raise ImproperlyConfigured(
            "JWT_PRIVATE_KEY is not a valid unencrypted PEM private key."
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ImproperlyConfigured("JWT_PRIVATE_KEY must be an RSA key.")
    return key


def _load_public_key(pem: str, name: str):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    try:
        key = serialization.load_pem_public_key(pem.encode())
    except ValueError:
        raise ImproperlyConfigured(f"{name} has an unreadable key.") from None
    # An EC key loads, then makes every RS256 check raise a TypeError (a 500).
    if not isinstance(key, rsa.RSAPublicKey):
        raise ImproperlyConfigured(f"{name} must hold RSA keys only.")
    return key


def _public_pem(private_key) -> str:
    from cryptography.hazmat.primitives import serialization

    return (
        private_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
        .strip()
    )


class DualTokenBackend(TokenBackend):
    def __init__(
        self,
        *args: Any,
        signing_algorithm: str = HS256,
        private_key: str = "",
        public_key: str = "",
        accept_hs256: bool = True,
        key_id: str = "",
        extra_public_keys: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        if signing_algorithm not in SIGNING_ALGORITHMS:
            raise ImproperlyConfigured(
                f"JWT_SIGNING_ALGORITHM must be one of {', '.join(SIGNING_ALGORITHMS)}."
            )
        private_key = _normalize_pem(private_key)
        public_key = _normalize_pem(public_key)
        # Loaded here, once; `encode` and `decode` use the objects, never the PEM text.
        private = None
        if private_key and (signing_algorithm == RS256 or not public_key):
            private = _load_private_key(private_key)
            if not public_key:
                public_key = _public_pem(private)
        if signing_algorithm == RS256:
            if private is None:
                raise ImproperlyConfigured(
                    "JWT_SIGNING_ALGORITHM=RS256 needs JWT_PRIVATE_KEY (PEM)."
                )
            if _public_pem(private) != public_key:
                raise ImproperlyConfigured("JWT_PUBLIC_KEY does not match JWT_PRIVATE_KEY.")
        if signing_algorithm == HS256 and not accept_hs256:
            raise ImproperlyConfigured(
                "JWT_ACCEPT_HS256=false while signing HS256 would refuse every token the api "
                "mints. Switch JWT_SIGNING_ALGORITHM to RS256 first."
            )
        self.signing_algorithm = signing_algorithm
        self._private_key = private if signing_algorithm == RS256 else None
        self._public_key = _load_public_key(public_key, "JWT_PUBLIC_KEY") if public_key else None
        # Verify-only keys during a key rotation (MIP-2687): the new key before the api signs
        # with it, then the old one until the last refresh token it signed has expired.
        self._extra_public_keys = [
            _load_public_key(pem, "JWT_EXTRA_PUBLIC_KEYS")
            for pem in parse_public_keys(extra_public_keys)
        ]
        self.accept_hs256 = accept_hs256
        self.key_id = key_id

    def encode(self, payload: dict[str, Any]) -> str:
        if self.signing_algorithm == HS256:
            return super().encode(payload)
        jwt_payload = payload.copy()
        if self.audience is not None:
            jwt_payload["aud"] = self.audience
        if self.issuer is not None:
            jwt_payload["iss"] = self.issuer
        headers = {"kid": self.key_id} if self.key_id else None
        return jwt.encode(
            jwt_payload,
            self._private_key,
            algorithm=RS256,
            headers=headers,
            json_encoder=self.json_encoder,
        )

    def decode(self, token: Any, verify: bool = True) -> dict[str, Any]:
        if not verify:
            return super().decode(token, verify=False)
        try:
            alg = jwt.get_unverified_header(token).get("alg")
        except jwt.InvalidTokenError as e:
            raise TokenBackendError("Token is invalid") from e
        if alg == HS256 and self.accept_hs256:
            accepted: list[Any] = [self.prepared_signing_key]
        elif alg == RS256 and (self._public_key or self._extra_public_keys):
            accepted = [k for k in (self._public_key, *self._extra_public_keys) if k]
        else:
            raise TokenBackendError("Invalid algorithm specified")
        # `super().decode` would pick the key from `self.algorithm`, so run the
        # same checks here with the algorithm and key fixed by the branch above.
        for key in accepted[:-1]:
            try:
                return self._decode_with(token, key, alg, other_key_next=True)
            except jwt.InvalidSignatureError:
                continue
        return self._decode_with(token, accepted[-1], alg)

    def _decode_with(
        self, token: Any, key: Any, alg: str, *, other_key_next: bool = False
    ) -> dict[str, Any]:
        from rest_framework_simplejwt.exceptions import TokenBackendExpiredToken

        try:
            return jwt.decode(
                token,
                key,
                algorithms=[alg],
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.get_leeway(),
                options={"verify_aud": self.audience is not None, "verify_signature": True},
            )
        except jwt.ExpiredSignatureError as e:
            raise TokenBackendExpiredToken("Token is expired") from e
        except jwt.InvalidTokenError as e:
            # Only a wrong signature may try the next key; a bad claim is final.
            if other_key_next and isinstance(e, jwt.InvalidSignatureError):
                raise
            raise TokenBackendError("Token is invalid") from e


def build_backend(settings) -> DualTokenBackend:
    sj = settings.SIMPLE_JWT
    return DualTokenBackend(
        sj["ALGORITHM"],
        sj["SIGNING_KEY"],
        signing_algorithm=settings.JWT_SIGNING_ALGORITHM,
        private_key=settings.JWT_PRIVATE_KEY,
        public_key=settings.JWT_PUBLIC_KEY,
        accept_hs256=settings.JWT_ACCEPT_HS256,
        key_id=settings.JWT_KEY_ID,
        extra_public_keys=settings.JWT_EXTRA_PUBLIC_KEYS,
    )


def install(settings) -> DualTokenBackend:
    """Make every simplejwt `Token` (access, refresh, DRF auth) use the dual backend."""
    from rest_framework_simplejwt import state
    from rest_framework_simplejwt.tokens import Token

    backend = build_backend(settings)
    state.token_backend = backend
    Token._token_backend = backend
    return backend
