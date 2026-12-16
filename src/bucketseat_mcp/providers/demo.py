"""Deterministic demo seat-map fixtures for offline development & `demo://` URLs."""

from __future__ import annotations

from ..schemas import SeatCell, SeatMapGrid, SourceRef, VenueTemplate, utc_now_iso


def build_demo_seat_map(slug: str, venue_template: VenueTemplate = "cinema") -> tuple[str, str, SeatMapGrid]:
    """Generate a realistic theater or concert seat grid for `demo://` URLs (explicitly labeled demo)."""
    is_concert = venue_template in ("arena", "hall")
    rows, cols = (8, 12) if is_concert else (8, 13)
    cells: list[SeatCell] = []
    for r in range(rows):
        row_label = chr(65 + r)
        seat_num = 1
        for c in range(cols):
            if not is_concert and c == 7:
                cells.append(
                    SeatCell(
                        id=f"{row_label}-aisle-{c}",
                        row_label=row_label,
                        row_index=r,
                        col_index=c,
                        seat_number=None,
                        state="aisle",
                        kind="standard",
                    )
                )
                continue
            num = seat_num
            seat_num += 1
            # Realistic occupancy pattern: center rows partially filled, good blocks still open
            taken = (r in (3, 4) and 3 <= c <= 6) or (r == 2 and c in (4, 5, 8)) or (r == 6 and c in (2, 3))
            kind = "premium" if 3 <= r <= 5 and 4 <= c <= 8 else ("wheelchair" if r == 0 and c in (0, 1) else "recliner")
            price = (128.0 if kind == "premium" else 84.0) if is_concert else (21.5 if kind == "premium" else 17.5)
            cells.append(
                SeatCell(
                    id=f"{row_label}-{num}",
                    row_label=row_label,
                    row_index=r,
                    col_index=c,
                    seat_number=num,
                    state="taken" if taken else "open",
                    kind=kind,  # type: ignore[arg-type]
                    price=price,
                    section="Orchestra" if is_concert else "Auditorium 4",
                )
            )

    source = SourceRef(
        provider_id="demo",
        label="Demo MCP",
        full_name="BucketSeat MCP Demo Fixture",
        supplied=["sample seat map", "optical telemetry"],
        tier="seat_map",
        checked_at=utc_now_iso(),
        from_cache=False,
        source_url=f"demo://{slug}",
        price_basis="face_value",
        transport="demo",
    )
    title = "Khruangbin — Live at Moody Center (Demo)" if is_concert else "Dune: Part Three — Dolby Cinema (Demo)"
    venue = "Moody Center ATX" if is_concert else "Alamo Drafthouse Mueller"
    grid = SeatMapGrid(
        id=f"demo-{slug}",
        rows=rows,
        cols=cols,
        screen_label="STAGE" if is_concert else "DOLBY SCREEN",
        venue_template=venue_template,
        cells=cells,
        source=source,
    )
    return title, venue, grid
