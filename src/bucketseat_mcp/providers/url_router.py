"""URL parser, provider classifier, and SSRF allowlist guard for ticketing URLs."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from ..schemas import Category, ProviderId, VenueTemplate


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
    category: Category = "movie"
    event_slug: str | None = None
    sections: tuple[str, ...] = ()
    rows: tuple[str, ...] = ()
    quantity: int | None = None
    ticket_classes: tuple[str, ...] = ()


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

_F1_EXCLUSION_PATTERNS = (
    re.compile(r"formula[\s\-_]+1\b", re.I),
    re.compile(r"\bf1[\s\-_]+(?:grand[\s\-_]+prix|gp|tickets?|grandstands?|race|austin|miami|vegas|las[\s\-_]+vegas|monaco|silverstone|cota|suzuka|monza)\b", re.I),
    re.compile(r"\b(?:austin|miami|las[\s\-_]+vegas|monaco|silverstone)[\s\-_]+f1\b", re.I),
    re.compile(r"grand[\s\-_]+prix[\s\-_]+tickets?\b", re.I),
)

_SPORTS_KEYWORDS = re.compile(
    r"\b(spurs|hawks|lakers|celtics|warriors|bulls|heat|bucks|nuggets|mavericks|rockets|suns|knicks|nets|"
    r"cowboys|chiefs|eagles|49ers|bills|ravens|lions|packers|texans|stallions|mariners|"
    r"nba|nfl|nhl|mlb|mls|ncaa|basketball|football|hockey|baseball|stadium|arena)\b",
    re.I,
)
_STADIUM_KEYWORDS = re.compile(r"\b(nfl|football|stadium|cowboys|chiefs|eagles|49ers|bills|ravens|lions|packers|texans|stallions|mariners|mlb|mls)\b", re.I)
_THEATER_KEYWORDS = re.compile(r"\b(symphony|opera|ballet|broadway|musical|theatre|theater|philharmonic|paramount)\b", re.I)


def is_f1_excluded(text: str) -> bool:
    """Return True when input references Formula 1 grandstands (explicitly out of scope for BucketSeat v2)."""
    if not text:
        return False
    return any(p.search(text) for p in _F1_EXCLUSION_PATTERNS)


def _split_csv_param(qs: dict[str, list[str]], *keys: str) -> tuple[str, ...]:
    items: list[str] = []
    for k in keys:
        for raw in qs.get(k, []):
            for part in raw.split(","):
                clean = part.strip()
                if clean and clean not in items:
                    items.append(clean)
    return tuple(items)


def _humanize_slug(raw_slug: str | None) -> str | None:
    if not raw_slug:
        return None
    slug = re.sub(r"-tickets(?:-\d{1,2}-\d{1,2}-\d{4})?$", "", raw_slug, flags=re.I)
    slug = re.sub(r"[-_]+", " ", slug).strip()
    return slug.title() if slug else None


def _classify_event_category(provider_id: ProviderId, default_template: VenueTemplate, text: str) -> tuple[Category, VenueTemplate]:
    if default_template == "cinema" or provider_id in ("alamo", "atom", "fandango", "amc", "cinemark"):
        return "movie", "cinema"
    if _SPORTS_KEYWORDS.search(text):
        return "sports", ("stadium" if _STADIUM_KEYWORDS.search(text) else "arena")
    if _THEATER_KEYWORDS.search(text):
        return "live_theater", "hall"
    return "concert", default_template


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
        if any(k in slug for k in ("flight", "aircraft", "plane", "a321", "787", "737", "e175")):
            template: VenueTemplate = "aircraft"
            category: Category = "flight"
        elif any(k in slug for k in ("train", "rail", "acela", "amtrak", "superliner", "regional")):
            template = "train"
            category = "train"
        elif any(k in slug for k in ("sport", "spurs", "nba", "nfl", "stadium", "bowl")):
            template = "stadium" if any(k in slug for k in ("nfl", "stadium", "football")) else "arena"
            category = "sports"
        elif any(k in slug for k in ("concert", "moody", "arena", "stubhub", "tm")):
            template = "arena"
            category = "concert"
        elif any(k in slug for k in ("theater", "theatre", "symphony", "hall")):
            template = "hall"
            category = "live_theater"
        else:
            template = "cinema"
            category = "movie"
        return ParsedTicketingUrl(
            url=url,
            provider_id="demo",
            provider_name="BucketSeat Demo Fixture",
            venue_template=template,
            supports_direct_api=True,
            session_id=slug or "cinema-default",
            category=category,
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
    sections = _split_csv_param(qs, "sections", "section", "sec")
    rows = _split_csv_param(qs, "rows", "row")
    ticket_classes = _split_csv_param(qs, "ticketClasses", "ticketClass")
    quantity: int | None = None
    raw_qty = (qs.get("quantity") or qs.get("qty") or [None])[0]
    if raw_qty is not None:
        try:
            q_int = int(raw_qty)
            if 1 <= q_int <= 20:
                quantity = q_int
        except ValueError:
            pass

    event_id: str | None = None
    event_slug: str | None = None
    path_parts = [p for p in parsed.path.split("/") if p]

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
        if path_parts and path_parts[0] != "event":
            event_slug = _humanize_slug(path_parts[0])

    # StubHub path form: /san-antonio-spurs-san-antonio-tickets-12-27-2026/event/161713862/
    if pid == "stubhub":
        m = re.search(r"/event/(\d+)", parsed.path)
        if m:
            event_id = m.group(1)
        if path_parts and path_parts[0] != "event":
            event_slug = _humanize_slug(path_parts[0])

    # SeatGeek path form: /san-antonio-spurs-tickets/.../12345678
    if pid == "seatgeek":
        m = re.search(r"/(\d{5,})(?:/)?$", parsed.path)
        if m:
            event_id = m.group(1)
        if path_parts:
            event_slug = _humanize_slug(path_parts[0])

    category, resolved_template = _classify_event_category(pid, template, f"{parsed.path} {event_slug or ''}")

    return ParsedTicketingUrl(
        url=url,
        provider_id=pid,
        provider_name=pname,
        venue_template=resolved_template,
        supports_direct_api=direct_api,
        cinema_id=cinema_id,
        session_id=session_id,
        event_id=event_id,
        category=category,
        event_slug=event_slug,
        sections=sections,
        rows=rows,
        quantity=quantity,
        ticket_classes=ticket_classes,
    )
