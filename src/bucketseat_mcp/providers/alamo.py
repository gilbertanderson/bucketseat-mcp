"""Direct JSON API extractor for Alamo Drafthouse per-session seat maps."""

from __future__ import annotations

from typing import Any

import httpx

from ..schemas import SeatCell, SeatMapGrid, SourceRef, utc_now_iso


def parse_alamo_seat_map(
    session_id: str,
    payload: dict[str, Any],
    source: SourceRef,
    screen_label: str = "SCREEN",
) -> SeatMapGrid | None:
    """Pure normalizer: converts Alamo's websales seating JSON into BucketSeat's SeatMapGrid."""
    areas = (payload.get("data") or {}).get("seatingData", {}).get("areas") or []
    raw_rows: list[dict[str, Any]] = []
    for area in areas:
        raw_rows.extend(area.get("rows") or [])
    if not raw_rows:
        return None

    max_col = 0
    for row in raw_rows:
        for seat in row.get("seats") or []:
            col = int(seat.get("columnIndex", 0))
            if col > max_col:
                max_col = col
    cols = max_col + 1
    cells: list[SeatCell] = []

    for row_index, row in enumerate(raw_rows):
        row_label = str(row.get("physicalName") or chr(65 + row_index))
        by_col = {int(s.get("columnIndex", 0)): s for s in (row.get("seats") or [])}
        seat_num = 1
        for col_index in range(cols):
            s = by_col.get(col_index)
            if not s:
                cells.append(
                    SeatCell(
                        id=f"{row_label}-aisle-{col_index}",
                        row_label=row_label,
                        row_index=row_index,
                        col_index=col_index,
                        seat_number=None,
                        state="aisle",
                        kind="standard",
                    )
                )
                continue
            num = seat_num
            seat_num += 1
            st = str(s.get("seatStatus", "")).upper()
            style = str(s.get("seatStyle", "")).upper()
            state = "open" if st == "EMPTY" else ("blocked" if st in ("BROKEN", "HOUSE") else "taken")
            kind = "wheelchair" if style == "WHEELCHAIR" else ("companion" if style == "COMPANION" else "recliner")
            price_cents = s.get("priceInCents")
            cells.append(
                SeatCell(
                    id=f"{row_label}-{num}",
                    row_label=row_label,
                    row_index=row_index,
                    col_index=col_index,
                    seat_number=num,
                    state=state,  # type: ignore[arg-type]
                    kind=kind,  # type: ignore[arg-type]
                    price=round(price_cents / 100.0, 2) if isinstance(price_cents, (int, float)) else None,
                )
            )

    return SeatMapGrid(
        id=f"alamo-{session_id}",
        rows=len(raw_rows),
        cols=cols,
        screen_label=screen_label,
        venue_template="cinema",
        cells=cells,
        source=source,
    )


async def fetch_alamo_seat_map_api(
    cinema_id: str,
    session_id: str,
    booking_url: str,
    client: httpx.AsyncClient | None = None,
) -> SeatMapGrid | None:
    """Fetch live Alamo seat availability directly from the public JSON endpoint."""
    endpoint = f"https://drafthouse.com/s/mother/v1/websales/tickets/seats/{cinema_id}/{session_id}"
    headers = {
        "Accept": "application/json",
        "User-Agent": "BucketSeat-MCP/0.1 (read-only live seat availability)",
    }
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=8.0)
    try:
        res = await http.get(endpoint, headers=headers)
        res.raise_for_status()
        payload = res.json()
    finally:
        if own_client:
            await http.aclose()

    source = SourceRef(
        provider_id="alamo",
        label="Alamo",
        full_name="Alamo Drafthouse Cinema",
        supplied=["open seat count", "live seat map", "list price"],
        tier="seat_map",
        checked_at=utc_now_iso(),
        from_cache=False,
        source_url=booking_url,
        price_basis="face_value",
        transport="api",
    )
    return parse_alamo_seat_map(session_id, payload, source)
