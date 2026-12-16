"""URL parser, provider classifier, and SSRF allowlist guard for ticketing URLs."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from ..schemas import ProviderId, VenueTemplate


@dataclass(frozen=True)
class ParsedTicketingUrl:
    url: str
    provider_id: ProviderId
    provider_name: str
    venue_template: VenueTemplate
    supports_direct_api: bool
    cinema_id: str | None = None
    session_id: str | None = None
    event_id: str | None = None


ALLOWED_HOSTS: list[tuple[str, ProviderId, str, VenueTemplate, bool]] = [
    ("drafthouse.com", "alamo", "Alamo Drafthouse Cinema", "cinema", True),
    ("atomtickets.com", "atom", "Atom Tickets", "cinema", False),
    ("fandango.com", "fandango", "Fandango", "cinema", False),
    ("amctheatres.com", "amc", "AMC Theatres", "cinema", True),
    ("cinemark.com", "cinemark", "Cinemark Theatres", "cinema", False),
    ("ticketmaster.com", "ticketmaster", "Ticketmaster", "arena", True),
    ("livenation.com", "ticketmaster", "Ticketmaster / Live Nation", "arena", True),
    ("stubhub.com", "stubhub", "StubHub", "arena", False),
    ("seatgeek.com", "seatgeek", "SeatGeek", "arena", True),
]


class UnsupportedUrlError(ValueError):
    """Raised when a URL is invalid, unsafe (SSRF/local), or not a supported ticketing domain."""


def parse_ticketing_url(raw_url: str) -> ParsedTicketingUrl:
    url = raw_url.strip()
    if not url:
        raise UnsupportedUrlError("URL cannot be empty.")

    # Explicit offline demo scheme for deterministic local testing and BucketSeat previewing.
    if url.startswith("demo://"):
        parsed = urlparse(url)
        slug = (parsed.netloc or parsed.path.lstrip("/")).lower()
        template: VenueTemplate = "arena" if any(k in slug for k in ("concert", "moody", "arena", "stubhub", "tm")) else "cinema"
        return ParsedTicketingUrl(
            url=url,
            provider_id="demo",
            provider_name="BucketSeat Demo Fixture",
            venue_template=template,
            supports_direct_api=True,
            session_id=slug or "cinema-default",
        )

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedUrlError(f"Only https:// ticketing URLs are allowed (got scheme '{parsed.scheme}').")

    host = (parsed.hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        raise UnsupportedUrlError("Local/private hosts are blocked for SSRF protection.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise UnsupportedUrlError("Private or reserved IP addresses are blocked.")
    except ValueError:
        pass

    matched = None
    for domain, pid, pname, template, direct_api in ALLOWED_HOSTS:
        if host == domain or host.endswith(f".{domain}"):
            matched = (pid, pname, template, direct_api)
            break

    if matched is None:
        supported = ", ".join(d for d, *_ in ALLOWED_HOSTS)
        raise UnsupportedUrlError(f"Unsupported ticketing host '{host}'. Supported domains: {supported}.")

    pid, pname, template, direct_api = matched
    qs = parse_qs(parsed.query)

    cinema_id = (qs.get("cinemaId") or qs.get("theaterId") or [None])[0]
    session_id = (qs.get("sessionId") or qs.get("showtimeId") or qs.get("tid") or [None])[0]
    event_id: str | None = None

    # Alamo path form: /austin/seats/0004/123456
    if pid == "alamo" and (not cinema_id or not session_id):
        m = re.search(r"/seats/(\d+)/(\d+)", parsed.path)
        if m:
            cinema_id, session_id = m.group(1), m.group(2)

    # Ticketmaster path form: /event/3A0061234567
    if pid == "ticketmaster":
        m = re.search(r"/event/([A-Za-z0-9]+)", parsed.path)
        if m:
            event_id = m.group(1)

    # StubHub path form: /event/153982341/
    if pid == "stubhub":
        m = re.search(r"/event/(\d+)", parsed.path)
        if m:
            event_id = m.group(1)

    return ParsedTicketingUrl(
        url=url,
        provider_id=pid,
        provider_name=pname,
        venue_template=template,
        supports_direct_api=direct_api,
        cinema_id=cinema_id,
        session_id=session_id,
        event_id=event_id,
    )
