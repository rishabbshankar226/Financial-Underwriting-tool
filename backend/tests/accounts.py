"""Synthetic Supabase accounts for tests: one ES256 key pair, two users, and minted access tokens."""

from __future__ import annotations

import json
import time
from typing import Any
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

PRIVATE_KEY = ec.generate_private_key(ec.SECP256R1())
KEY_ID = "spreadline-test-signing-key"
SUPABASE_URL = "http://127.0.0.1:54321"
ISSUER = SUPABASE_URL + "/auth/v1"
USER_A = "0a0a0a0a-0000-4000-8000-00000000000a"
USER_B = "0b0b0b0b-0000-4000-8000-00000000000b"
_UNSET: Any = object()


def public_jwk(private_key: ec.EllipticCurvePrivateKey = PRIVATE_KEY, kid: str = KEY_ID) -> dict[str, Any]:
    jwk: dict[str, Any] = json.loads(ECAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(kid=kid, alg="ES256", use="sig")
    return jwk


JWKS = json.dumps({"keys": [public_jwk()]})


def mint(
    user: str = USER_A,
    *,
    private_key: ec.EllipticCurvePrivateKey = PRIVATE_KEY,
    kid: str = KEY_ID,
    algorithm: str = "ES256",
    lifetime: int = 3600,
    **claims: Any,
) -> str:
    """A Supabase-shaped user access token. Pass a claim as `_UNSET` to drop it."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "iss": ISSUER,
        "aud": "authenticated",
        "sub": user,
        "role": "authenticated",
        "iat": now,
        "exp": now + lifetime,
        "session_id": str(uuid4()),
        "email": f"{user[:8]}@example.test",
        "is_anonymous": False,
        "aal": "aal1",
    }
    payload.update(claims)
    payload = {key: value for key, value in payload.items() if value is not _UNSET}
    return jwt.encode(payload, private_key, algorithm=algorithm, headers={"kid": kid})


def bearer(user: str = USER_A) -> dict[str, str]:
    return {"Authorization": "Bearer " + mint(user)}


UNSET = _UNSET
