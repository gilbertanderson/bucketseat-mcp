"""Per-user Role-Based Access Control (RBAC) for BucketSeat MCP tools and transports.

Demonstrates production MCP multi-tenant security:
- `viewer`: read-only cached / direct JSON API lookups (Alamo, demo); no live headless browser or CDP attach.
- `pro`: direct APIs + Playwright live session extraction across Atom, Fandango, Ticketmaster, StubHub, Alamo, AMC.
- `admin`: full access including attaching to a local Chrome CDP debugging session (`connect_over_cdp`) and circuit reset.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from typing import Literal

from .schemas import ProviderId, SessionMode

Role = Literal["viewer", "pro", "admin"]


def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuthenticatedCaller:
    user_id: str
    role: Role
    authenticated: bool


class TokenAuthenticator:
    """Verifies SHA-256 hashed per-user API keys (`Bearer` or `X-API-Key`) for tunnel & cloud safety.

    - Reads optional `BUCKETSEAT_API_KEYS` env var: `token1:gilbert:admin,token2:guest:viewer`.
    - Auto-generates a one-time random admin token on startup if none is supplied, so zero-infra
      `cloudflared` tunnels are protected immediately with a ready-to-open Quest/Meta Glasses URL.
    - Unauthenticated requests fall back to read-only `viewer` (or `401` when `strict=True`).
    """

    def __init__(
        self,
        *,
        tokens: dict[str, tuple[str, Role]] | None = None,
        strict: bool | None = None,
    ) -> None:
        self.strict = strict if strict is not None else os.getenv("BUCKETSEAT_STRICT_AUTH", "0") == "1"
        self._hashed_keys: dict[str, tuple[str, Role]] = {}
        self.ephemeral_admin_token: str | None = None

        if tokens:
            for raw_tok, (uid, role) in tokens.items():
                self._hashed_keys[hash_api_token(raw_tok)] = (uid, role)

        raw_env = os.getenv("BUCKETSEAT_API_KEYS", "").strip()
        if raw_env:
            for entry in raw_env.split(","):
                parts = [p.strip() for p in entry.split(":")]
                if len(parts) == 3 and parts[0] and parts[1] and parts[2] in ROLE_DEFAULTS:
                    self._hashed_keys[hash_api_token(parts[0])] = (parts[1], parts[2])  # type: ignore[arg-type]

        if not self._hashed_keys:
            tok = secrets.token_urlsafe(24)
            self.ephemeral_admin_token = tok
            self._hashed_keys[hash_api_token(tok)] = ("gilbert", "admin")

    def authenticate(self, raw_token: str | None) -> AuthenticatedCaller | None:
        if raw_token:
            candidate = hash_api_token(raw_token.strip())
            for stored_hash, (uid, role) in self._hashed_keys.items():
                if hmac.compare_digest(candidate, stored_hash):
                    return AuthenticatedCaller(user_id=uid, role=role, authenticated=True)
            return None
        if self.strict:
            return None
        return AuthenticatedCaller(user_id="anonymous-viewer", role="viewer", authenticated=False)


@dataclass(frozen=True)
class UserPolicy:
    user_id: str
    role: Role
    allowed_providers: frozenset[ProviderId]
    allow_playwright: bool
    allow_cdp: bool
    daily_calls_limit: int
    daily_browser_sessions_limit: int
    daily_budget_usd: float


ROLE_DEFAULTS: dict[Role, dict] = {
    "viewer": {
        "allowed_providers": frozenset({"alamo", "demo", "seatgeek", "ticketmaster", "duffel", "airlabs", "amtrak_gtfs", "amtraker"}),
        "allow_playwright": False,
        "allow_cdp": False,
        "daily_calls_limit": 40,
        "daily_browser_sessions_limit": 0,
        "daily_budget_usd": 0.25,
    },
    "pro": {
        "allowed_providers": frozenset({"alamo", "amc", "atom", "fandango", "cinemark", "seatgeek", "ticketmaster", "stubhub", "duffel", "airlabs", "amtrak_gtfs", "amtraker", "demo"}),
        "allow_playwright": True,
        "allow_cdp": False,
        "daily_calls_limit": 250,
        "daily_browser_sessions_limit": 30,
        "daily_budget_usd": 2.50,
    },
    "admin": {
        "allowed_providers": frozenset({"alamo", "amc", "atom", "fandango", "cinemark", "seatgeek", "ticketmaster", "stubhub", "duffel", "airlabs", "amtrak_gtfs", "amtraker", "demo"}),
        "allow_playwright": True,
        "allow_cdp": True,
        "daily_calls_limit": 2000,
        "daily_browser_sessions_limit": 250,
        "daily_budget_usd": 25.00,
    },
}


class AccessDeniedError(PermissionError):
    """Raised when a user's role or provider allowlist forbids an MCP tool invocation."""


class AccessController:
    """Resolves user identity -> UserPolicy and enforces per-user tool/provider/transport ACLs."""

    def __init__(self, custom_roles: dict[str, Role] | None = None, default_role: Role | None = None) -> None:
        env_default = os.getenv("BUCKETSEAT_DEFAULT_ROLE", "admin").strip().lower()
        self._default_role: Role = default_role or (env_default if env_default in ROLE_DEFAULTS else "admin")  # type: ignore[assignment]
        self._user_roles: dict[str, Role] = {
            "local-dev": "admin",
            "gilbert": "admin",
            "demo-viewer": "viewer",
            "anonymous-viewer": "viewer",
            "pro-user": "pro",
        }
        if custom_roles:
            self._user_roles.update(custom_roles)

        # Optional env override: BUCKETSEAT_USER_ROLES="alice:viewer,bob:pro,gilbert:admin"
        raw_env = os.getenv("BUCKETSEAT_USER_ROLES", "").strip()
        if raw_env:
            for pair in raw_env.split(","):
                if ":" in pair:
                    uid, role = [p.strip() for p in pair.split(":", 1)]
                    if uid and role in ROLE_DEFAULTS:
                        self._user_roles[uid] = role  # type: ignore[assignment]

    def resolve(self, user_id: str | None, *, role_override: Role | None = None) -> UserPolicy:
        uid = (user_id or "local-dev").strip() or "local-dev"
        role: Role = role_override or self._user_roles.get(uid, self._default_role)
        cfg = ROLE_DEFAULTS[role]
        return UserPolicy(
            user_id=uid,
            role=role,
            allowed_providers=cfg["allowed_providers"],
            allow_playwright=cfg["allow_playwright"],
            allow_cdp=cfg["allow_cdp"],
            daily_calls_limit=cfg["daily_calls_limit"],
            daily_browser_sessions_limit=cfg["daily_browser_sessions_limit"],
            daily_budget_usd=cfg["daily_budget_usd"],
        )

    def authorize_inspect(
        self,
        user_id: str | None,
        provider_id: ProviderId,
        session_mode: SessionMode,
        *,
        role_override: Role | None = None,
    ) -> UserPolicy:
        policy = self.resolve(user_id, role_override=role_override)
        if provider_id not in policy.allowed_providers:
            raise AccessDeniedError(
                f"User '{policy.user_id}' (role={policy.role}) is not permitted to query provider '{provider_id}'."
            )
        if session_mode == "cdp" and not policy.allow_cdp:
            raise AccessDeniedError(
                f"User '{policy.user_id}' (role={policy.role}) cannot attach to a local Chrome CDP session (admin role required)."
            )
        if session_mode == "playwright" and not policy.allow_playwright:
            raise AccessDeniedError(
                f"User '{policy.user_id}' (role={policy.role}) cannot launch live Playwright browser sessions (pro or admin role required)."
            )
        return policy

    def authorize_admin(self, user_id: str | None, *, role_override: Role | None = None) -> UserPolicy:
        policy = self.resolve(user_id, role_override=role_override)
        if policy.role != "admin":
            raise AccessDeniedError(f"Admin role required for this operation (user '{policy.user_id}' has role={policy.role}).")
        return policy
