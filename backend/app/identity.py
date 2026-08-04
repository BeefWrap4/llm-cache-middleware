from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from typing import Any

import httpx


@dataclass(frozen=True)
class TrustedIdentity:
    subject_id: str
    workspace_id: str
    roles: list[str]
    clearance: int
    claim_version: str
    expires_at: int
    service: bool
    stub: bool = False

    def model_dump(self) -> dict[str, Any]:
        return asdict(self)


class IdentityError(RuntimeError):
    def __init__(self, status_code: int, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


class EnterpriseIdentityClient:
    """Keycloak OIDC adapter. APIs trust claims returned by authenticated introspection only."""

    def __init__(self) -> None:
        self.issuer_url = os.environ["IAM_ISSUER_URL"].rstrip("/")
        self.backchannel_url = os.getenv("IAM_BACKCHANNEL_URL", self.issuer_url).rstrip("/")
        self.audience = os.environ["IDENTITY_AUDIENCE"]
        self.client_id = os.environ["IAM_CLIENT_ID"]
        self.client_secret = os.environ["IAM_CLIENT_SECRET"]
        self._async_client: httpx.AsyncClient | None = None

    async def verify(self, authorization: str | None) -> TrustedIdentity:
        if not authorization or not authorization.startswith("Bearer "):
            raise IdentityError(401, "IDENTITY_CONTEXT_MISSING")
        token = authorization.removeprefix("Bearer ").strip()
        try:
            if self._async_client is None:
                self._async_client = httpx.AsyncClient(timeout=10.0)
            response = await self._async_client.post(
                f"{self.backchannel_url}/protocol/openid-connect/token/introspect",
                data={"token": token, "token_type_hint": "access_token"},
                auth=(self.client_id, self.client_secret),
            )
        except httpx.HTTPError as error:
            raise IdentityError(503, "IAM_UNAVAILABLE", retryable=True) from error
        if response.status_code != 200:
            raise IdentityError(503 if response.status_code >= 500 else 401, "IAM_INTROSPECTION_FAILED", retryable=response.status_code >= 500)
        claims = response.json()
        if not claims.get("active"):
            raise IdentityError(401, "IDENTITY_TOKEN_INACTIVE")
        audience = claims.get("aud", [])
        audiences = [audience] if isinstance(audience, str) else list(audience)
        if self.audience not in audiences:
            raise IdentityError(403, "IDENTITY_AUDIENCE_MISMATCH")
        try:
            realm_access = claims.get("realm_access") or {}
            roles = realm_access.get("roles") or claims.get("roles") or []
            return TrustedIdentity(
                subject_id=str(claims["sub"]),
                workspace_id=str(claims["workspace_id"]),
                roles=sorted({str(role) for role in roles}),
                clearance=int(claims["clearance"]),
                claim_version=str(claims.get("claim_version", "keycloak")),
                expires_at=int(claims["exp"]),
                service=str(claims.get("preferred_username", "")).startswith("service-account-"),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise IdentityError(503, "IAM_CLAIMS_INVALID") from error

    async def aclose(self) -> None:
        if self._async_client is not None:
            await self._async_client.aclose()
            self._async_client = None

    def health(self) -> dict[str, Any]:
        try:
            response = httpx.get(f"{self.backchannel_url}/.well-known/openid-configuration", timeout=5.0)
            response.raise_for_status()
            body = response.json()
            return {"status": "ready", "provider": "keycloak", "issuer": body["issuer"], "stub": False}
        except (httpx.HTTPError, KeyError, ValueError) as error:
            return {"status": "unavailable", "provider": "keycloak", "stub": False, "error": type(error).__name__}
