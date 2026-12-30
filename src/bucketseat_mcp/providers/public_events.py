"""Curated offline public-events catalog, sports section resolver, and optional SeatGeek/Ticketmaster adapters.

Explicitly excludes Formula 1 grandstands (temporary per-race seating configs).
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

import httpx

from ..schemas import (
    Category,
    PublicEventSummary,
    SectionOfferSummary,
    SourceRef,
    VenueTemplate,
    utc_now_iso,
)
from .demo import build_demo_seat_map
from .transport import build_aircraft_seat_map, build_train_seat_map

# Known StubHub / provider numeric section ID mappings for standardized venues.
_KNOWN_SECTION_ID_MAP: dict[tuple[VenueTemplate, str], str] = {
    ("arena", "149077"): "207",
    ("arena", "149078"): "208",
    ("arena", "149075"): "205",
    ("arena", "149072"): "202",
    ("arena", "149105"): "105",
    ("arena", "149108"): "108",
}

_CAPROCK_SECTIONS: list[SectionOfferSummary] = [
    SectionOfferSummary(section="207", level="Upper Level", min_price=178, sightline_score=92, best_row=4, available_count=6, badge="Amazing"),
    SectionOfferSummary(section="205", level="Upper Level", min_price=172, sightline_score=86, best_row=5, available_count=4, badge="Best Value"),
    SectionOfferSummary(section="105", level="Lower Level", min_price=332, sightline_score=94, best_row=3, available_count=5, badge="Amazing"),
    SectionOfferSummary(section="108", level="Lower Level", min_price=361, sightline_score=95, best_row=2, available_count=3, badge="Low"),
    SectionOfferSummary(section="Floor A", level="Courtside", min_price=720, sightline_score=96, best_row=1, available_count=2, badge="Low"),
]

_PECAN_SECTIONS: list[SectionOfferSummary] = [
    SectionOfferSummary(section="108", level="Lower Level", min_price=125, sightline_score=91, best_row=4, available_count=8, badge="Amazing"),
    SectionOfferSummary(section="120", level="Lower Level", min_price=138, sightline_score=89, best_row=5, available_count=6, badge="Best Value"),
    SectionOfferSummary(section="309", level="Upper Level", min_price=65, sightline_score=78, best_row=2, available_count=9, badge="Best Value"),
]


def section_summaries_for_template(venue_template: VenueTemplate) -> list[SectionOfferSummary]:
    if venue_template == "arena":
        return [s.model_copy(deep=True) for s in _CAPROCK_SECTIONS]
    if venue_template == "stadium":
        return [s.model_copy(deep=True) for s in _PECAN_SECTIONS]
    return []


def resolve_section_token(section_tokens: Sequence[str], venue_template: VenueTemplate) -> str | None:
    """Resolve raw URL section parameters (human names or StubHub numeric IDs) to a canonical 3D bowl section."""
    if not section_tokens:
        return None
    for raw in section_tokens:
        token = raw.strip()
        if not token:
            continue
        mapped = _KNOWN_SECTION_ID_MAP.get((venue_template, token))
        if mapped:
            return mapped
        # Accept explicit short labels like "207", "105", "Floor A"
        lower = token.lower()
        for sec in section_summaries_for_template(venue_template):
            if sec.section.lower() == lower or sec.section.lower().replace(" ", "") == lower.replace(" ", ""):
                return sec.section
        if len(token) <= 10 and not (token.isdigit() and len(token) >= 5):
            return token
    return "207" if venue_template == "arena" else ("108" if venue_template == "stadium" else None)


def build_offline_public_events(*, postal_code: str = "78724", include_seat_maps: bool = False) -> list[PublicEventSummary]:
    """Return canonical deterministic public event catalog covering movies, concerts, theater, sports, flights, and trains."""
    now = utc_now_iso()

    def _src(pid: str, label: str, full: str, tier: str, url: str, basis: str = "all_in") -> SourceRef:
        return SourceRef(
            provider_id=pid,  # type: ignore[arg-type]
            label=label,
            full_name=full,
            supplied=["public listing snapshot", "sightline score"],
            tier=tier,  # type: ignore[arg-type]
            checked_at=now,
            from_cache=False,
            source_url=url,
            price_basis=basis,  # type: ignore[arg-type]
            transport="demo",
        )

    events: list[PublicEventSummary] = []

    # Movie
    m_src = _src("alamo", "Alamo", "Alamo Drafthouse Cinema", "seat_map", "https://drafthouse.com/austin/theater/mueller", "face_value")
    m_grid = build_demo_seat_map("dune-part-three", "cinema")[2] if include_seat_maps else None
    events.append(
        PublicEventSummary(
            id="dune-thu-mueller-1900",
            category="movie",
            title="Dune: Part Three",
            subtitle="Denis Villeneuve · Sci-Fi / Adventure",
            venue_name="Alamo Drafthouse Mueller",
            venue_template="cinema",
            city="Austin",
            state="TX",
            postal_code="78723",
            starts_at_local="2026-12-17T19:00:00",
            date_key="2026-12-17",
            provider_id="alamo",
            provider_name="Alamo Drafthouse Cinema",
            status="plenty",
            min_price=18.5,
            max_price=20.5,
            price_basis="face_value",
            booking_url="https://drafthouse.com/austin/theater/mueller",
            format_tags=["Dolby Atmos", "Recliners"],
            source=m_src,
            seat_map=m_grid,
        )
    )

    # Concert
    c_src = _src("seatgeek", "SeatGeek", "SeatGeek", "listing_inventory", "https://seatgeek.com/", "all_in")
    c_grid = build_demo_seat_map("khruangbin-moody", "arena")[2] if include_seat_maps else None
    events.append(
        PublicEventSummary(
            id="sg-khruangbin-fri",
            category="concert",
            title="Khruangbin",
            subtitle="A La Sala Winter Run · Moody Center",
            venue_name="Moody Center ATX",
            venue_template="arena",
            city="Austin",
            state="TX",
            postal_code="78712",
            starts_at_local="2026-12-18T20:00:00",
            date_key="2026-12-18",
            provider_id="seatgeek",
            provider_name="SeatGeek",
            status="plenty",
            min_price=74,
            max_price=310,
            price_basis="all_in",
            booking_url="https://seatgeek.com/",
            format_tags=["Seated", "Floor GA"],
            source=c_src,
            seat_map=c_grid,
        )
    )

    # Live Theater
    t_src = _src("ticketmaster", "Ticketmaster", "Ticketmaster", "seat_map", "https://www.austintheatre.org/", "face_value")
    events.append(
        PublicEventSummary(
            id="tm-paramount-pops-fri",
            category="live_theater",
            title="Austin Symphony Holiday Pops",
            subtitle="Live Orchestra · The Paramount Theatre",
            venue_name="The Paramount Theatre",
            venue_template="hall",
            city="Austin",
            state="TX",
            postal_code="78701",
            starts_at_local="2026-12-18T19:30:00",
            date_key="2026-12-18",
            provider_id="ticketmaster",
            provider_name="Ticketmaster",
            status="plenty",
            min_price=54,
            max_price=112,
            price_basis="face_value",
            booking_url="https://www.austintheatre.org/",
            format_tags=["Orchestra", "Balcony"],
            source=t_src,
        )
    )

    # Sports — NBA & NFL
    nba_src = _src("stubhub", "StubHub", "StubHub", "listing_inventory", "https://www.stubhub.com/", "all_in")
    events.append(
        PublicEventSummary(
            id="spurs-hawks-arena",
            category="sports",
            title="Atlanta Hawks at San Antonio Spurs",
            subtitle="NBA Regular Season · 360° Arena Bowl",
            venue_name="Frost Bank Center · Caprock 3D Arena",
            venue_template="arena",
            city="San Antonio",
            state="TX",
            postal_code="78219",
            starts_at_local="2026-12-14T18:00:00",
            date_key="2026-12-14",
            provider_id="stubhub",
            provider_name="StubHub",
            status="plenty",
            min_price=166,
            max_price=720,
            price_basis="all_in",
            booking_url="https://www.stubhub.com/san-antonio-spurs-san-antonio-tickets-12-27-2026/event/161713862/",
            format_tags=["NBA", "360° 3D Bowl"],
            source=nba_src,
            section_summaries=section_summaries_for_template("arena"),
        )
    )

    nfl_src = _src("seatgeek", "SeatGeek", "SeatGeek", "listing_inventory", "https://seatgeek.com/", "all_in")
    events.append(
        PublicEventSummary(
            id="stallions-mariners-stadium",
            category="sports",
            title="Stallions vs. Mariners",
            subtitle="Pro Football · Open-Air Stadium Bowl",
            venue_name="Pecan Grove Stadium",
            venue_template="stadium",
            city="Austin",
            state="TX",
            postal_code="78712",
            starts_at_local="2026-12-17T13:00:00",
            date_key="2026-12-17",
            provider_id="seatgeek",
            provider_name="SeatGeek",
            status="plenty",
            min_price=65,
            max_price=240,
            price_basis="all_in",
            booking_url="https://seatgeek.com/",
            format_tags=["Pro Football", "360° 3D Bowl"],
            source=nfl_src,
            section_summaries=section_summaries_for_template("stadium"),
        )
    )

    # Flights
    fl_src = _src("duffel", "Duffel", "Duffel Air Seat Maps (Sandbox)", "seat_map", "https://duffel.com/docs/api/seat-maps", "all_in")
    for fid, title, route, code, op, price in [
        ("flt-dl-402-b738", "ATL → AUS · Delta Air Lines DL 402", "ATL → AUS", "B737-MAX8", "Delta Air Lines", 198.0),
        ("flt-b6-418-a321neo", "AUS → JFK · JetBlue B6 418", "AUS → JFK", "A321neo", "JetBlue", 189.0),
        ("flt-ba-190-b789", "AUS → LHR · British Airways BA 190", "AUS → LHR", "B787-9", "British Airways", 642.0),
    ]:
        grid = (
            build_aircraft_seat_map(grid_id=fid, model_code=code, operator=op, route_label=route, base_price=price, source=fl_src)  # type: ignore[arg-type]
            if include_seat_maps
            else None
        )
        events.append(
            PublicEventSummary(
                id=fid,
                category="flight",
                title=title,
                subtitle=f"{code} · Cabin seat preview",
                venue_name="Austin-Bergstrom International (AUS)",
                venue_template="aircraft",
                city="Austin",
                state="TX",
                postal_code=postal_code,
                starts_at_local="2026-12-17T08:30:00",
                date_key="2026-12-17",
                provider_id="duffel",
                provider_name="Duffel Air Seat Maps",
                status="plenty",
                min_price=price,
                max_price=round(price * 2.1),
                price_basis="all_in",
                booking_url="https://duffel.com/docs/api/seat-maps",
                format_tags=[code, "Nonstop"],
                source=fl_src,
                seat_map=grid,
            )
        )

    # Trains
    tr_src = _src("amtrak_gtfs", "Amtrak GTFS", "Amtrak Public Schedule GTFS", "seat_map", "https://mobilitydatabase.org/feeds/gtfs/mdb-11", "unknown")
    for tid, title, route, code, quiet, price in [
        ("trn-acela-2154", "WAS → NYP · Amtrak Acela #2154", "WAS → NYP", "ACELA", True, 129.0),
        ("trn-regional-172", "WAS → BOS · Northeast Regional #172", "WAS → BOS", "REGIONAL", False, 76.0),
        ("trn-superliner-22", "AUS → CHI · Texas Eagle #22", "AUS → CHI", "SUPERLINER", False, 112.0),
    ]:
        grid = (
            build_train_seat_map(grid_id=tid, model_code=code, operator="Amtrak", route_label=route, base_price=price, quiet_car=quiet, source=tr_src)  # type: ignore[arg-type]
            if include_seat_maps
            else None
        )
        events.append(
            PublicEventSummary(
                id=tid,
                category="train",
                title=title,
                subtitle=f"{code} · Facing & 4-top table preview",
                venue_name="Washington Union Station" if "WAS" in route else "Austin Amtrak Station",
                venue_template="train",
                city="Washington" if "WAS" in route else "Austin",
                state="DC" if "WAS" in route else "TX",
                postal_code="20002" if "WAS" in route else "78703",
                starts_at_local="2026-12-17T09:05:00",
                date_key="2026-12-17",
                provider_id="amtrak_gtfs",
                provider_name="Amtrak Public Schedule GTFS",
                status="plenty",
                min_price=price,
                max_price=round(price * 1.15),
                price_basis="unknown",
                booking_url="https://mobilitydatabase.org/feeds/gtfs/mdb-11",
                format_tags=["Quiet Car", "4-Top Tables"] if quiet else ["2-2 Coach", "Panoramic Windows"],
                source=tr_src,
                seat_map=grid,
            )
        )

    return events


def _map_seatgeek_category(raw_type: str) -> tuple[Category, VenueTemplate]:
    low = raw_type.lower()
    if any(k in low for k in ("nfl", "football", "mlb", "baseball", "soccer", "mls")):
        return "sports", "stadium"
    if any(k in low for k in ("nba", "basketball", "nhl", "hockey", "sports")):
        return "sports", "arena"
    if any(k in low for k in ("theater", "broadway", "classical", "symphony", "opera")):
        return "live_theater", "hall"
    return "concert", "arena"


async def fetch_seatgeek_events(
    *,
    query: str = "",
    postal_code: str = "78724",
    client_id: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[PublicEventSummary]:
    """Optional live SeatGeek public discovery adapter (requires SEATGEEK_CLIENT_ID)."""
    cid = client_id or os.getenv("SEATGEEK_CLIENT_ID", "").strip()
    if not cid:
        return []
    params: dict[str, Any] = {"client_id": cid, "per_page": 10}
    if query.strip():
        params["q"] = query.strip()
    if postal_code.strip():
        params["postal_code"] = postal_code.strip()

    own = client is None
    http = client or httpx.AsyncClient(timeout=8.0)
    try:
        res = await http.get("https://api.seatgeek.com/2/events", params=params)
        res.raise_for_status()
        payload = res.json()
    finally:
        if own:
            await http.aclose()

    out: list[PublicEventSummary] = []
    now = utc_now_iso()
    for ev in (payload.get("events") or [])[:10]:
        if not isinstance(ev, dict):
            continue
        venue = ev.get("venue") or {}
        stats = ev.get("stats") or {}
        cat, tpl = _map_seatgeek_category(str(ev.get("type") or ""))
        starts = str(ev.get("datetime_local") or now)
        url = str(ev.get("url") or "https://seatgeek.com/")
        src = SourceRef(
            provider_id="seatgeek",
            label="SeatGeek",
            full_name="SeatGeek",
            supplied=["live listing count", "all-in price range"],
            tier="listing_inventory",
            checked_at=now,
            from_cache=False,
            source_url=url,
            price_basis="all_in",
            attribution_text="Powered by SeatGeek",
            transport="api",
        )
        out.append(
            PublicEventSummary(
                id=f"sg-{ev.get('id')}",
                category=cat,
                title=str(ev.get("short_title") or ev.get("title") or "Live Event"),
                subtitle=str(ev.get("type") or "").replace("_", " ").title() or None,
                venue_name=str(venue.get("name") or "Live Venue"),
                venue_template=tpl,
                city=str(venue.get("city") or ""),
                state=str(venue.get("state") or ""),
                postal_code=str(venue.get("postal_code") or postal_code),
                starts_at_local=starts,
                date_key=starts[:10],
                provider_id="seatgeek",
                provider_name="SeatGeek",
                status="plenty" if (stats.get("listing_count") or 0) > 25 else "limited",
                min_price=float(stats["lowest_price"]) if isinstance(stats.get("lowest_price"), (int, float)) else None,
                max_price=float(stats["highest_price"]) if isinstance(stats.get("highest_price"), (int, float)) else None,
                price_basis="all_in",
                booking_url=url,
                format_tags=[tpl.title()],
                source=src,
                section_summaries=section_summaries_for_template(tpl),
            )
        )
    return out


async def fetch_ticketmaster_events(
    *,
    query: str = "",
    postal_code: str = "78724",
    api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[PublicEventSummary]:
    """Optional live Ticketmaster Discovery v2 adapter (requires TICKETMASTER_API_KEY)."""
    key = api_key or os.getenv("TICKETMASTER_API_KEY", "").strip()
    if not key:
        return []
    params: dict[str, Any] = {"apikey": key, "size": 10}
    if query.strip():
        params["keyword"] = query.strip()
    if postal_code.strip():
        params["postalCode"] = postal_code.strip()

    own = client is None
    http = client or httpx.AsyncClient(timeout=8.0)
    try:
        res = await http.get("https://app.ticketmaster.com/discovery/v2/events.json", params=params)
        res.raise_for_status()
        payload = res.json()
    finally:
        if own:
            await http.aclose()

    embedded = payload.get("_embedded") or {}
    out: list[PublicEventSummary] = []
    now = utc_now_iso()
    for ev in (embedded.get("events") or [])[:10]:
        if not isinstance(ev, dict):
            continue
        venues = (ev.get("_embedded") or {}).get("venues") or [{}]
        venue = venues[0] if venues else {}
        classifications = ev.get("classifications") or [{}]
        seg = str(((classifications[0] if classifications else {}).get("segment") or {}).get("name") or "")
        cat: Category = "sports" if "sport" in seg.lower() else ("live_theater" if "arts" in seg.lower() or "theatre" in seg.lower() else "concert")
        vname = str(venue.get("name") or "Live Venue")
        tpl: VenueTemplate = "stadium" if "stadium" in vname.lower() else ("hall" if cat == "live_theater" else "arena")
        dates = (ev.get("dates") or {}).get("start") or {}
        date_key = str(dates.get("localDate") or now[:10])
        time_str = str(dates.get("localTime") or "19:30:00")
        prices = ev.get("priceRanges") or [{}]
        p0 = prices[0] if prices else {}
        url = str(ev.get("url") or "https://www.ticketmaster.com/")
        src = SourceRef(
            provider_id="ticketmaster",
            label="Ticketmaster",
            full_name="Ticketmaster",
            supplied=["primary sale status", "face-value price range"],
            tier="status_only",
            checked_at=now,
            from_cache=False,
            source_url=url,
            price_basis="face_value",
            transport="api",
        )
        out.append(
            PublicEventSummary(
                id=f"tm-{ev.get('id')}",
                category=cat,
                title=str(ev.get("name") or "Live Event"),
                subtitle=seg or None,
                venue_name=vname,
                venue_template=tpl,
                city=str((venue.get("city") or {}).get("name") or ""),
                state=str((venue.get("state") or {}).get("stateCode") or ""),
                postal_code=str(venue.get("postalCode") or postal_code),
                starts_at_local=f"{date_key}T{time_str}",
                date_key=date_key,
                provider_id="ticketmaster",
                provider_name="Ticketmaster",
                status="unverified",
                min_price=float(p0["min"]) if isinstance(p0.get("min"), (int, float)) else None,
                max_price=float(p0["max"]) if isinstance(p0.get("max"), (int, float)) else None,
                price_basis="face_value",
                booking_url=url,
                format_tags=[seg or tpl.title()],
                source=src,
                section_summaries=section_summaries_for_template(tpl),
            )
        )
    return out
