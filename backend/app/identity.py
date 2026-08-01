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
    stub: bool

    def model_dump(self) -> dict[str, Any]:
        return asdict(self)


class IdentityError(RuntimeError):
    def __init__(self, status_code: int, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


class EnterpriseIdentityClient:
    def __init__(self) -> None:
        self.base_url = os.environ["IAM_URL"].rstrip("/")
        self.audience = os.environ["IDENTITY_AUDIENCE"]
        self.client_id = os.environ["IAM_CLIENT_ID"]
        self.client_secret = os.environ["IAM_CLIENT_SECRET"]
        self._async_client: httpx.AsyncClient | None = None

    def demo_session(self, username: str = "demo-user", password: str = "demo-password") -> dict[str, Any]:
        try:
            response = httpx.post(
                f"{self.base_url}/iam/v1/token",
                json={"username": username, "password": password, "audience": self.audience},
                timeout=10.0,
            )
        except httpx.HTTPError as error:
            raise IdentityError(503, "IAM_UNAVAILABLE", retryable=True) from error
        if response.status_code != 200:
            raise IdentityError(response.status_code, "IAM_LOGIN_REJECTED")
        return response.json()

    async def verify(self, authorization: str | None) -> TrustedIdentity:
        if not authorization or not authorization.startswith("Bearer "):
            raise IdentityError(401, "IDENTITY_CONTEXT_MISSING")
        token = authorization.removeprefix("Bearer ").strip()
        try:
            if self._async_client is None:
                self._async_client = httpx.AsyncClient(timeout=10.0)
            response = await self._async_client.post(
                f"{self.base_url}/iam/v1/introspect",
                json={
                    "token": token,
                    "audience": self.audience,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
            )
        except httpx.HTTPError as error:
            raise IdentityError(503, "IAM_UNAVAILABLE", retryable=True) from error
        if response.status_code != 200:
            raise IdentityError(503 if response.status_code >= 500 else response.status_code, "IAM_INTROSPECTION_FAILED", retryable=response.status_code >= 500)
        claims = response.json()
        if not claims.get("active"):
            raise IdentityError(401, "IDENTITY_TOKEN_INACTIVE")
        try:
            return TrustedIdentity(
                subject_id=str(claims["subject_id"]),
                workspace_id=str(claims["workspace_id"]),
                roles=[str(role) for role in claims["roles"]],
                clearance=int(claims["clearance"]),
                claim_version=str(claims["claim_version"]),
                expires_at=int(claims["expires_at"]),
                service=bool(claims["service"]),
                stub=bool(claims["stub"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise IdentityError(503, "IAM_CLAIMS_INVALID") from error

    async def aclose(self) -> None:
        if self._async_client is not None:
            await self._async_client.aclose()
            self._async_client = None

    def health(self) -> dict[str, Any]:
        try:
            response = httpx.get(f"{self.base_url}/health/ready", timeout=5.0)
            response.raise_for_status()
            body = response.json()
            return {"status": body["status"], "stub": body.get("stub", False), "dataset_version": body.get("dataset_version")}
        except (httpx.HTTPError, KeyError, ValueError) as error:
            return {"status": "unavailable", "stub": True, "error": type(error).__name__}
