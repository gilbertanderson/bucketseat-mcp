"""Pure XHR/GraphQL JSON & DOM seat-map extractors + honest CAPTCHA/bot-gate detector.

Supports interactive seat maps captured from:
- Atom Tickets (XHR `seatMap.rows` / `auditorium.rows` + ARIA buttons)
- Fandango (XHR `seatingChart.rows` / `areas[].rows` + DOM seat buttons)
- Ticketmaster (facets / `rows` / SVG seat elements)
- StubHub (listings grouped by section/row + DOM seats)
- Alamo Drafthouse (fallback if opened via browser session)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..schemas import ProviderId, SeatCell, SeatMapGrid, SourceRef, VenueTemplate
from .alamo import parse_alamo_seat_map

BOT_GATE_PATTERNS = [
    re.compile(r"verify\s+you\s+are\s+(?:a\s+)?human", re.I),
    re.compile(r"pardon\s+our\s+interruption", re.I),
    re.compile(r"access\s+to\s+this\s+page\s+has\s+been\s+denied", re.I),
    re.compile(r"cf-turnstile|challenges\.cloudflare\.com", re.I),
    re.compile(r"g-recaptcha|hcaptcha\.com|px-captcha|datadome", re.I),
    re.compile(r"your\s+browsing\s+activity\s+has\s+been\s+paused", re.I),
]


def detect_bot_gate(status_code: int | None, title: str, text_snippet: str) -> str | None:
    """Detect CAPTCHA or anti-bot walls honestly so the MCP stops and returns the direct booking URL."""
    if status_code in (403, 429):
        return f"Ticketing site returned HTTP {status_code} (rate-limited or bot-protected)."
    combined = f"{title}\n{text_snippet[:4000]}"
    for pattern in BOT_GATE_PATTERNS:
        if pattern.search(combined):
            return "Ticketing site presented a human verification / CAPTCHA gate; open the booking URL directly in your browser."
    return None


def _normalize_seat_state(raw_state: Any, available_flag: Any = None) -> str:
    if isinstance(available_flag, bool):
        return "open" if available_flag else "taken"
    s = str(raw_state or "").strip().lower()
    if s in ("open", "available", "empty", "selectable", "a", "0", "true"):
        return "open"
    if s in ("aisle", "gap", "space", "empty_space", "none"):
        return "aisle"
    if s in ("blocked", "broken", "house", "unavailable", "held"):
        return "blocked"
    return "taken"


def _normalize_seat_kind(raw_kind: Any) -> str:
    s = str(raw_kind or "").strip().lower()
    if "wheel" in s or "ada" in s or "accessible" in s:
        return "wheelchair"
    if "companion" in s:
        return "companion"
    if "reclin" in s or "loung" in s:
        return "recliner"
    if "prem" in s or "vip" in s or "imax" in s or "dolby" in s or "plush" in s:
        return "premium"
    return "standard"


def extract_seat_map_from_json(
    payload: dict[str, Any],
    *,
    provider_id: ProviderId,
    source: SourceRef,
    venue_template: VenueTemplate = "cinema",
    screen_label: str = "SCREEN",
) -> SeatMapGrid | None:
    """Attempt to normalize captured XHR/GraphQL JSON from Atom, Fandango, Alamo, Ticketmaster, or StubHub."""
    # 1. Alamo schema
    if isinstance(payload.get("data"), dict) and "seatingData" in payload["data"]:
        grid = parse_alamo_seat_map(f"{provider_id}-xhr", payload, source, screen_label=screen_label)
        if grid:
            return grid

    # 2. Atom Tickets / Fandango / Cinemark / generic cinema `rows` schema
    candidate_rows = (
        (payload.get("seatMap") or {}).get("rows")
        or (payload.get("seatingChart") or {}).get("rows")
        or (payload.get("auditorium") or {}).get("rows")
        or payload.get("rows")
    )
    if not candidate_rows and isinstance(payload.get("areas"), list):
        candidate_rows = []
        for area in payload["areas"]:
            if isinstance(area, dict) and isinstance(area.get("rows"), list):
                candidate_rows.extend(area["rows"])

    if isinstance(candidate_rows, list) and candidate_rows:
        cells: list[SeatCell] = []
        max_cols = 0
        for row_idx, row in enumerate(candidate_rows):
            if not isinstance(row, dict):
                continue
            row_label = str(row.get("rowLabel") or row.get("name") or row.get("physicalName") or chr(65 + row_idx))
            seats = row.get("seats") or row.get("cells") or []
            if not isinstance(seats, list):
                continue
            max_cols = max(max_cols, len(seats))
            seat_num_counter = 1
            for col_idx, seat in enumerate(seats):
                if not isinstance(seat, dict):
                    continue
                state = _normalize_seat_state(
                    seat.get("status") or seat.get("state") or seat.get("seatStatus"),
                    seat.get("available") if "available" in seat else seat.get("isAvailable"),
                )
                if state == "aisle":
                    cells.append(
                        SeatCell(
                            id=f"{row_label}-aisle-{col_idx}",
                            row_label=row_label,
                            row_index=row_idx,
                            col_index=col_idx,
                            seat_number=None,
                            state="aisle",
                            kind="standard",
                        )
                    )
                    continue
                raw_num = seat.get("seatNumber") or seat.get("number") or seat.get("name")
                try:
                    num = int(re.sub(r"[^0-9]", "", str(raw_num))) if raw_num is not None else seat_num_counter
                except ValueError:
                    num = seat_num_counter
                seat_num_counter += 1
                price_raw = seat.get("price") or seat.get("amount")
                price: float | None = None
                if isinstance(price_raw, (int, float)):
                    price = round(price_raw / 100.0, 2) if price_raw > 500 else float(price_raw)
                elif isinstance(price_raw, dict) and isinstance(price_raw.get("amount"), (int, float)):
                    price = float(price_raw["amount"])
                cells.append(
                    SeatCell(
                        id=f"{row_label}-{num}",
                        row_label=row_label,
                        row_index=row_idx,
                        col_index=col_idx,
                        seat_number=num,
                        state=state,  # type: ignore[arg-type]
                        kind=_normalize_seat_kind(seat.get("type") or seat.get("kind") or seat.get("seatType")),  # type: ignore[arg-type]
                        price=price,
                        section=seat.get("section"),
                    )
                )
        if cells and max_cols > 0:
            return SeatMapGrid(
                id=f"{provider_id}-live",
                rows=len(candidate_rows),
                cols=max_cols,
                screen_label="STAGE" if venue_template in ("arena", "hall") else screen_label,
                venue_template=venue_template,
                cells=cells,
                source=source,
            )

    # 3. StubHub / Ticketmaster listing-inventory schema (`listings` or `items` with section/row/price)
    listings = payload.get("listings") or payload.get("items") or payload.get("offers")
    if isinstance(listings, list) and listings and isinstance(listings[0], dict) and (
        "row" in listings[0] or "section" in listings[0]
    ):
        return _build_grid_from_event_listings(listings, provider_id, source, venue_template)

    return None


def _build_grid_from_event_listings(
    listings: list[dict[str, Any]],
    provider_id: ProviderId,
    source: SourceRef,
    venue_template: VenueTemplate,
) -> SeatMapGrid | None:
    """Convert StubHub/Ticketmaster section+row listings into a navigable SeatMapGrid."""
    rows_by_label: dict[str, list[dict[str, Any]]] = {}
    for item in listings[:120]:
        row_label = str(item.get("row") or item.get("rowName") or "GA").strip()[:6]
        rows_by_label.setdefault(row_label, []).append(item)
    if not rows_by_label:
        return None

    sorted_labels = sorted(rows_by_label.keys())[:10]
    cols = 10
    cells: list[SeatCell] = []
    for r_idx, row_label in enumerate(sorted_labels):
        items = rows_by_label[row_label]
        open_count = min(cols, sum(int(i.get("quantity") or i.get("availableTickets") or 2) for i in items))
        min_price = min(
            (
                float(i.get("price") or (i.get("priceWithFees") or {}).get("amount") or 0)
                for i in items
                if (i.get("price") or (i.get("priceWithFees") or {}).get("amount"))
            ),
            default=None,
        )
        section = str(items[0].get("section") or items[0].get("sectionName") or "Floor")
        for c_idx in range(cols):
            is_open = c_idx < open_count
            cells.append(
                SeatCell(
                    id=f"{row_label}-{c_idx + 1}",
                    row_label=row_label,
                    row_index=r_idx,
                    col_index=c_idx,
                    seat_number=c_idx + 1,
                    state="open" if is_open else "taken",
                    kind="premium" if r_idx < 3 else "standard",
                    price=min_price if is_open else None,
                    section=section,
                )
            )
    return SeatMapGrid(
        id=f"{provider_id}-listings",
        rows=len(sorted_labels),
        cols=cols,
        screen_label="STAGE",
        venue_template=venue_template if venue_template != "cinema" else "arena",
        cells=cells,
        source=source,
    )


@dataclass(frozen=True)
class DomSeatDescriptor:
    label: str
    disabled: bool = False
    row: str | None = None
    seat: str | None = None
    status: str | None = None
    price: float | None = None


_ROW_SEAT_RE = re.compile(r"row\s+([A-Z]{1,2})\b.*?\bseat\s+(\d+)", re.I)
_COMPACT_SEAT_RE = re.compile(r"\b([A-Z])-?(\d{1,2})\b")


def extract_seat_map_from_dom_seats(
    descriptors: list[DomSeatDescriptor],
    *,
    provider_id: ProviderId,
    source: SourceRef,
    venue_template: VenueTemplate = "cinema",
) -> SeatMapGrid | None:
    """Normalize ARIA/data-attribute seat buttons scraped from an interactive web seat map."""
    parsed: list[tuple[str, int, str, str, float | None]] = []
    for d in descriptors:
        row_label = d.row
        seat_num_str = d.seat
        if not row_label or not seat_num_str:
            m = _ROW_SEAT_RE.search(d.label) or _COMPACT_SEAT_RE.search(d.label)
            if not m:
                continue
            row_label, seat_num_str = m.group(1).upper(), m.group(2)
        try:
            seat_num = int(seat_num_str)
        except ValueError:
            continue
        low = f"{d.label} {d.status or ''}".lower()
        is_taken = d.disabled or any(w in low for w in ("sold", "taken", "occupied", "unavailable", "reserved"))
        state = "taken" if is_taken else "open"
        kind = _normalize_seat_kind(low)
        parsed.append((row_label, seat_num, state, kind, d.price))

    if len(parsed) < 4:
        return None

    row_labels = sorted({p[0] for p in parsed})
    row_to_idx = {r: i for i, r in enumerate(row_labels)}
    max_seat = max(p[1] for p in parsed)
    cols = min(24, max(4, max_seat))

    by_pos: dict[tuple[str, int], tuple[str, str, float | None]] = {}
    for r, s, st, kind, price in parsed:
        if 1 <= s <= cols:
            by_pos[(r, s)] = (st, kind, price)

    cells: list[SeatCell] = []
    for r_label in row_labels:
        r_idx = row_to_idx[r_label]
        for c_idx in range(cols):
            s_num = c_idx + 1
            hit = by_pos.get((r_label, s_num))
            if hit is None:
                cells.append(
                    SeatCell(
                        id=f"{r_label}-aisle-{c_idx}",
                        row_label=r_label,
                        row_index=r_idx,
                        col_index=c_idx,
                        seat_number=None,
                        state="aisle",
                        kind="standard",
                    )
                )
            else:
                st, kind, price = hit
                cells.append(
                    SeatCell(
                        id=f"{r_label}-{s_num}",
                        row_label=r_label,
                        row_index=r_idx,
                        col_index=c_idx,
                        seat_number=s_num,
                        state=st,  # type: ignore[arg-type]
                        kind=kind,  # type: ignore[arg-type]
                        price=price,
                    )
                )

    return SeatMapGrid(
        id=f"{provider_id}-dom",
        rows=len(row_labels),
        cols=cols,
        screen_label="STAGE" if venue_template in ("arena", "hall") else "SCREEN",
        venue_template=venue_template,
        cells=cells,
        source=source,
    )
