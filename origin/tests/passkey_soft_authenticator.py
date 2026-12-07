"""A software WebAuthn authenticator for tests (MIP-2980, plan section 13).

It makes the same bytes a phone or laptop would: an ES256 key pair, a `none`-attestation
registration response and signed assertions, in the JSON shape `@simplewebauthn/browser` posts.
Real verification runs against them (py_webauthn); nothing is mocked. Every knob a bypass test
needs is a parameter: the origin, the RP ID hash, the user-verified flag, the counter, the
challenge, the signing key.
"""

from __future__ import annotations

import hashlib
import json
import os

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url

FLAG_UP = 0x01
FLAG_UV = 0x04
FLAG_BE = 0x08
FLAG_BS = 0x10
FLAG_AT = 0x40


def _b64(data: bytes) -> str:
    return bytes_to_base64url(data)


class SoftAuthenticator:
    def __init__(
        self,
        *,
        rp_id: str = "localhost",
        origin: str = "http://localhost:3000",
        user_verified: bool = True,
        backup_eligible: bool = False,
        backup_state: bool = False,
        credential_id: bytes | None = None,
        aaguid: bytes = b"\x00" * 16,
    ):
        self.rp_id = rp_id
        self.origin = origin
        self.user_verified = user_verified
        self.backup_eligible = backup_eligible
        self.backup_state = backup_state
        self.credential_id = credential_id or os.urandom(32)
        self.aaguid = aaguid
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.sign_count = 0

    # -- helpers ------------------------------------------------------------------------------
    def _flags(self, *, attested: bool, user_verified: bool | None = None) -> int:
        uv = self.user_verified if user_verified is None else user_verified
        flags = FLAG_UP
        if uv:
            flags |= FLAG_UV
        if self.backup_eligible:
            flags |= FLAG_BE
        if self.backup_state:
            flags |= FLAG_BS
        if attested:
            flags |= FLAG_AT
        return flags

    def _cose_key(self) -> bytes:
        nums = self.key.public_key().public_numbers()
        return cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: nums.x.to_bytes(32, "big"),
                -3: nums.y.to_bytes(32, "big"),
            }
        )

    def _client_data(self, type_: str, challenge: bytes, origin: str | None) -> bytes:
        return json.dumps(
            {
                "type": type_,
                "challenge": _b64(challenge),
                "origin": origin or self.origin,
                "crossOrigin": False,
            }
        ).encode()

    # -- ceremonies ---------------------------------------------------------------------------
    def register(
        self,
        challenge: bytes,
        *,
        origin: str | None = None,
        rp_id: str | None = None,
        user_verified: bool | None = None,
        transports: list[str] | None = None,
    ) -> dict:
        rp_hash = hashlib.sha256((rp_id or self.rp_id).encode()).digest()
        auth_data = (
            rp_hash
            + bytes([self._flags(attested=True, user_verified=user_verified)])
            + self.sign_count.to_bytes(4, "big")
            + self.aaguid
            + len(self.credential_id).to_bytes(2, "big")
            + self.credential_id
            + self._cose_key()
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        client_data = self._client_data("webauthn.create", challenge, origin)
        return {
            "id": _b64(self.credential_id),
            "rawId": _b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64(client_data),
                "attestationObject": _b64(attestation),
                "transports": transports if transports is not None else ["internal", "hybrid"],
            },
            "clientExtensionResults": {},
            "authenticatorAttachment": "platform",
        }

    def assert_(
        self,
        challenge: bytes,
        *,
        origin: str | None = None,
        rp_id: str | None = None,
        user_verified: bool | None = None,
        sign_count: int | None = None,
        user_handle: bytes | None = None,
        key: ec.EllipticCurvePrivateKey | None = None,
    ) -> dict:
        # A counting authenticator goes up by one per use; a synced one passes sign_count=0.
        self.sign_count = self.sign_count + 1 if sign_count is None else sign_count
        rp_hash = hashlib.sha256((rp_id or self.rp_id).encode()).digest()
        auth_data = (
            rp_hash
            + bytes([self._flags(attested=False, user_verified=user_verified)])
            + self.sign_count.to_bytes(4, "big")
        )
        client_data = self._client_data("webauthn.get", challenge, origin)
        signature = (key or self.key).sign(
            auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        response = {
            "clientDataJSON": _b64(client_data),
            "authenticatorData": _b64(auth_data),
            "signature": _b64(signature),
        }
        if user_handle is not None:
            response["userHandle"] = _b64(user_handle)
        return {
            "id": _b64(self.credential_id),
            "rawId": _b64(self.credential_id),
            "type": "public-key",
            "response": response,
            "clientExtensionResults": {},
            "authenticatorAttachment": "platform",
        }
