"""Per-user Role-Based Access Control (RBAC) for BucketSeat MCP tools and transports.

Demonstrates production MCP multi-tenant security:
- `viewer`: read-only cached / direct JSON API lookups (Alamo, demo); no live headless browser or CDP attach.
- `pro`: direct APIs + Playwright live session extraction across Atom, Fandango, Ticketmaster, StubHub, Alamo, AMC.
- `admin`: full access including attaching to a local Chrome CDP debugging session (`connect_over_cdp`) and circuit reset.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

from .schemas import ProviderId, SessionMode

Role = Literal["viewer", "pro", "admin"]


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
        "allowed_providers": frozenset({"alamo", "demo", "seatgeek", "ticketmaster"}),
        "allow_playwright": False,
        "allow_cdp": False,
        "daily_calls_limit": 40,
        "daily_browser_sessions_limit": 0,
        "daily_budget_usd": 0.25,
    },
    "pro": {
        "allowed_providers": frozenset({"alamo", "amc", "atom", "fandango", "cinemark", "seatgeek", "ticketmaster", "stubhub", "demo"}),
        "allow_playwright": True,
        "allow_cdp": False,
        "daily_calls_limit": 250,
        "daily_browser_sessions_limit": 30,
        "daily_budget_usd": 2.50,
    },
    "admin": {
        "allowed_providers": frozenset({"alamo", "amc", "atom", "fandango", "cinemark", "seatgeek", "ticketmaster", "stubhub", "demo"}),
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

    def resolve(self, user_id: str | None) -> UserPolicy:
        uid = (user_id or "local-dev").strip() or "local-dev"
        role: Role = self._user_roles.get(uid, self._default_role)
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

    def authorize_inspect(self, user_id: str | None, provider_id: ProviderId, session_mode: SessionMode) -> UserPolicy:
        policy = self.resolve(user_id)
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

    def authorize_admin(self, user_id: str | None) -> UserPolicy:
        policy = self.resolve(user_id)
        if policy.role != "admin":
            raise AccessDeniedError(f"Admin role required for this operation (user '{policy.user_id}' has role={policy.role}).")
        return policy
