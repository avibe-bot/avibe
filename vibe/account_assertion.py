"""Verify an account assertion against the instance's configured issuer."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import jwt
from jwt import PyJWKClient


def verify_rs256_assertion(
    token: str,
    *,
    issuer: str,
    jwks_uri: str,
    token_type: str,
    audience: str,
    required_claims: Collection[str],
    leeway: int = 0,
    strict_audience: bool = False,
) -> dict[str, Any]:
    header = jwt.get_unverified_header(token)
    if (
        header.get("alg") != "RS256"
        or header.get("typ") != token_type
        or not isinstance(header.get("kid"), str)
        or not header["kid"]
    ):
        raise jwt.InvalidTokenError("Invalid assertion header")
    signing_key = PyJWKClient(jwks_uri, timeout=5).get_signing_key_from_jwt(token)
    return jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        audience=audience,
        issuer=issuer,
        leeway=leeway,
        options={"require": list(required_claims), "strict_aud": strict_audience},
    )
