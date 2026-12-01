"""OAuth access-token verification for the tunnel-only MCP listener."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import jwt
from fastapi import HTTPException, status
from jwt import PyJWKClient

from app.config import settings
from app.knowledge import Principal


def _oauth_configuration() -> tuple[str, str, str, str, dict[str, Any]]:
    issuer, audience, resource, jwks_url = (
        settings.MCP_OAUTH_ISSUER,
        settings.MCP_OAUTH_AUDIENCE,
        settings.MCP_OAUTH_RESOURCE,
        settings.MCP_OAUTH_JWKS_URL,
    )
    if not all((issuer, audience, resource, jwks_url)) or not resource.startswith("https://"):
        raise RuntimeError("Tunnel OAuth settings are incomplete.")
    try:
        subjects = json.loads(settings.MCP_OAUTH_SUBJECTS_JSON)
    except json.JSONDecodeError as error:
        raise RuntimeError("Tunnel OAuth subject mapping is invalid.") from error
    if not isinstance(subjects, dict):
        raise RuntimeError("Tunnel OAuth subject mapping is invalid.")
    return issuer, audience, resource, jwks_url, subjects


def protected_resource_metadata() -> dict[str, Any]:
    issuer, _, resource, _, _ = _oauth_configuration()
    scopes = [item.strip() for item in settings.MCP_OAUTH_SCOPES.split(",") if item.strip()]
    return {"resource": resource, "authorization_servers": [issuer], "scopes_supported": scopes}


def bearer_challenge() -> str:
    resource = protected_resource_metadata()["resource"]
    return f'Bearer resource_metadata="{resource}/.well-known/oauth-protected-resource", scope="rfp:propose rfp:publish"'


async def oauth_principal(authorization: str | None, required_permission: str | None = None) -> Principal:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth access token required.", headers={"WWW-Authenticate": bearer_challenge()})
    issuer, audience, _, jwks_url, subjects = _oauth_configuration()
    token = authorization.removeprefix("Bearer ")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") not in {"RS256", "ES256"}:
            raise jwt.InvalidAlgorithmError("Unsupported signing algorithm")
        key_client = PyJWKClient(jwks_url, cache_keys=True, lifespan=3600, timeout=10)
        signing_key = await asyncio.to_thread(key_client.get_signing_key_from_jwt, token)
        claims = jwt.decode(token, signing_key.key, algorithms=[header["alg"]], audience=audience, issuer=issuer,
                            options={"require": ["exp", "iss", "sub", "aud"]})
    except jwt.PyJWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth access token is invalid.", headers={"WWW-Authenticate": bearer_challenge()})
    subject = claims["sub"]
    mapping = subjects.get(f"{claims['iss']}|{subject}")
    if not isinstance(mapping, dict):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="OAuth user is not authorized for this connector.")
    roles, scopes = mapping.get("roles"), mapping.get("scopes")
    if not isinstance(roles, list) or not isinstance(scopes, list):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="OAuth user mapping is invalid.")
    token_permissions = set(claims.get("permissions", []))
    token_permissions.update(str(claims.get("scope", "")).split())
    if required_permission and required_permission not in token_permissions:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="OAuth token lacks the required connector permission.")
    return Principal(subject=subject, roles=frozenset(roles), scopes=frozenset(scopes))
