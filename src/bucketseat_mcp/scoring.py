"""Seat sightline scoring, THX/SMPTE optical telemetry, and contiguous-block analysis.

Mirrors BucketSeat's shared/scoring.ts so MCP-scored seat blocks and 3D optical metrics
match the WebXR frontend identically.
"""

from __future__ import annotations

import math

from .schemas import (
    AvailabilityStatus,
    OpticalMetrics,
    SeatBlock,
    SeatCell,
    SeatMapGrid,
    SeatQualitySummary,
    VenueTemplate,
)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def score_seat_cell(cell: SeatCell, rows: int, cols: int) -> tuple[int, bool, bool, str]:
    row_ratio = 0.5 if rows <= 1 else cell.row_index / (rows - 1)
    col_ratio = 0.5 if cols <= 1 else cell.col_index / (cols - 1)

    is_front = row_ratio < 0.22
    is_extreme_side = col_ratio < 0.16 or col_ratio > 0.84

    depth_penalty = (0.62 - row_ratio) * 1.15 if row_ratio < 0.62 else (row_ratio - 0.62) * 0.55
    depth_score = _clamp(1.0 - depth_penalty, 0.0, 1.0)

    center_dist = abs(col_ratio - 0.5) * 2.0
    center_score = _clamp(1.0 - center_dist * 0.85, 0.0, 1.0)

    raw = round((depth_score * 0.58 + center_score * 0.42) * 100)
    score = int(_clamp(raw, 15, 99))

    depth_desc = (
        "Front row"
        if is_front
        else "Lower-mid row"
        if row_ratio < 0.45
        else "Center-depth row"
        if row_ratio <= 0.78
        else "Back row"
    )
    side_desc = (
        "centered"
        if center_dist < 0.25
        else ("far left" if is_extreme_side else "left of center")
        if col_ratio < 0.5
        else ("far right" if is_extreme_side else "right of center")
    )
    caveat = (
        " · steep upward neck tilt"
        if is_front
        else " · angled view of screen"
        if is_extreme_side
        else " · clear sightline"
    )
    return score, is_front, is_extreme_side, f"{depth_desc}, {side_desc}{caveat}."


def compute_optical_metrics(
    cell: SeatCell,
    rows: int,
    cols: int,
    venue_template: VenueTemplate = "cinema",
) -> OpticalMetrics:
    col_spacing = 0.88
    row_spacing = 1.18
    row_rise = 0.36
    first_row_z = 4.6
    eye_offset_y = 1.12

    x = (cell.col_index - (cols - 1) / 2.0) * col_spacing
    y = 0.35 + cell.row_index * row_rise + eye_offset_y
    z = first_row_z + cell.row_index * row_spacing

    width = max(11.6, cols * col_spacing + 2.8)
    screen_w = min(width - 1.6, 12.2 if venue_template == "arena" else 11.2 if venue_template == "hall" else 10.8)
    screen_y = 3.6 if venue_template == "arena" else 2.8 if venue_template == "hall" else 3.25
    screen_z = -0.5

    dz = max(1.2, z - screen_z)
    dx = abs(x)
    dy = screen_y - y
    dist_m = math.sqrt(dx * dx + dy * dy + dz * dz)

    left_angle = math.atan2(-screen_w / 2.0 - x, dz)
    right_angle = math.atan2(screen_w / 2.0 - x, dz)
    screen_fov_deg = round(abs(right_angle - left_angle) * (180.0 / math.pi))
    neck_pitch_deg = round(math.atan2(dy, math.hypot(dx, dz)) * (180.0 / math.pi))
    off_axis_deg = round(math.atan2(dx, dz) * (180.0 / math.pi))
    distance_ft = max(8, round(dist_m * 3.28084))

    row_ratio = 0.5 if rows <= 1 else cell.row_index / (rows - 1)
    if row_ratio < 0.22 or neck_pitch_deg >= 16:
        thx_band = "Close"
    elif off_axis_deg >= 24:
        thx_band = "Angled"
    elif 34 <= screen_fov_deg <= 56 and neck_pitch_deg <= 10 and off_axis_deg <= 15:
        thx_band = "Optimal"
    else:
        thx_band = "Good"

    return OpticalMetrics(
        screen_fov_deg=screen_fov_deg,
        neck_pitch_deg=neck_pitch_deg,
        off_axis_deg=off_axis_deg,
        distance_ft=distance_ft,
        thx_band=thx_band,
    )


def analyze_seat_map(grid: SeatMapGrid, party_size: int = 2) -> SeatQualitySummary:
    size = max(1, party_size)
    by_row: dict[int, list[SeatCell]] = {}
    total_seats = 0
    open_seats = 0
    good_seats_open = 0

    for cell in grid.cells:
        if cell.state == "aisle":
            continue
        total_seats += 1
        if cell.state == "open":
            open_seats += 1
            _, is_front, is_side, _ = score_seat_cell(cell, grid.rows, grid.cols)
            if not is_front and not is_side:
                good_seats_open += 1
        by_row.setdefault(cell.row_index, []).append(cell)

    max_adjacent_run = 0
    blocks_available = 0
    best_block: SeatBlock | None = None
    has_good_block = False

    for row_cells in by_row.values():
        row_cells.sort(key=lambda c: c.col_index)
        run: list[SeatCell] = []

        def flush_run() -> None:
            nonlocal max_adjacent_run, blocks_available, best_block, has_good_block
            if not run:
                return
            if len(run) > max_adjacent_run:
                max_adjacent_run = len(run)
            if len(run) >= size:
                blocks_available += len(run) // size
                for i in range(0, len(run) - size + 1):
                    sl = run[i : i + size]
                    scored = [score_seat_cell(c, grid.rows, grid.cols) for c in sl]
                    avg_score = round(sum(s[0] for s in scored) / size)
                    is_front = any(s[1] for s in scored)
                    is_side = all(s[2] for s in scored)
                    if not is_front and not is_side:
                        has_good_block = True
                    first, last = sl[0], sl[-1]
                    n1 = first.seat_number if first.seat_number is not None else first.col_index + 1
                    n2 = last.seat_number if last.seat_number is not None else last.col_index + 1
                    seat_nums = f"Seat {n1}" if size == 1 else f"Seats {n1}-{n2}"
                    candidate = SeatBlock(
                        seat_ids=[c.id for c in sl],
                        row_label=first.row_label,
                        label=f"Row {first.row_label} · {seat_nums}",
                        score=avg_score,
                        reason=scored[size // 2][3],
                        is_front_row=is_front,
                        is_extreme_side=is_side,
                    )
                    if best_block is None or candidate.score > best_block.score:
                        best_block = candidate
            run.clear()

        for i, curr in enumerate(row_cells):
            prev = row_cells[i - 1] if i > 0 else None
            contiguous = prev is not None and curr.col_index == prev.col_index + 1
            if not contiguous:
                flush_run()
            if curr.state == "open":
                run.append(curr)
            else:
                flush_run()
        flush_run()

    only_poor = open_seats > 0 and (not has_good_block or blocks_available == 0)
    return SeatQualitySummary(
        total_seats=total_seats,
        open_seats=open_seats,
        usable_open_seats=open_seats,
        max_adjacent_run=max_adjacent_run,
        blocks_available=blocks_available,
        good_seats_open=good_seats_open,
        best_block=best_block,
        only_poor_seats_left=only_poor,
    )


def status_from_summary(summary: SeatQualitySummary, party_size: int = 2) -> AvailabilityStatus:
    if summary.open_seats == 0:
        return "sold_out"
    if summary.max_adjacent_run < party_size or summary.only_poor_seats_left:
        return "almost_gone"
    ratio = summary.open_seats / summary.total_seats if summary.total_seats > 0 else 0.0
    if ratio > 0.30 and summary.good_seats_open >= party_size:
        return "plenty"
    if ratio >= 0.10:
        return "limited"
    return "almost_gone"
