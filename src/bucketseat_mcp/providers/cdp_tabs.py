"""Read-only Chrome CDP tab discovery filtered strictly to supported ticketing domains.

Allows Meta VR & Meta Glasses users to 1-tap any already-open Atom Tickets, Fandango,
Alamo Drafthouse, Ticketmaster, or StubHub tab on their laptop without typing URLs,
while NEVER exposing unrelated browser tabs (email, banking, private tabs, etc.).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

from ..schemas import ProviderId, VenueTemplate
from .url_router import UnsupportedUrlError, parse_ticketing_url


@dataclass(frozen=True)
class OpenTicketingTab:
    tab_id: str
    title: str
    url: str
    provider_id: ProviderId
    provider_name: str
    venue_template: VenueTemplate

    def to_wire(self) -> dict[str, str]:
        return {
            "tabId": self.tab_id,
            "title": self.title,
            "url": self.url,
            "providerId": self.provider_id,
            "providerName": self.provider_name,
            "venueTemplate": self.venue_template,
        }


def filter_ticketing_tabs(raw_targets: list[dict]) -> list[OpenTicketingTab]:
    """Pure allowlist filter: returns only 'page' targets whose URL matches a supported ticketing host."""
    tabs: list[OpenTicketingTab] = []
    for target in raw_targets:
        if target.get("type") not in (None, "page"):
            continue
        url = str(target.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        try:
            parsed = parse_ticketing_url(url)
        except UnsupportedUrlError:
            continue
        tabs.append(
            OpenTicketingTab(
                tab_id=str(target.get("id") or ""),
                title=str(target.get("title") or parsed.provider_name).strip() or parsed.provider_name,
                url=parsed.url,
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                venue_template=parsed.venue_template,
            )
        )
    return tabs


async def list_open_cdp_ticketing_tabs(
    cdp_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[OpenTicketingTab]:
    """Query Chrome DevTools `/json/list` read-only and return only supported ticketing tabs."""
    endpoint = (cdp_url or os.getenv("BUCKETSEAT_CDP_URL") or "http://127.0.0.1:9222").rstrip("/")
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=3.0)
    try:
        res = await http.get(f"{endpoint}/json/list")
        res.raise_for_status()
        payload = res.json()
        if not isinstance(payload, list):
            return []
        return filter_ticketing_tabs(payload)
    finally:
        if own_client:
            await http.aclose()
