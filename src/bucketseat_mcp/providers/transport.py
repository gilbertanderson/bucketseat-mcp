"""Aircraft & railcar cabin parser, standardized geometry builders, and optional Amtraker v3 adapter.

Mirrors `sightline-xr/shared/transportData.ts` so BucketSeat Web/XR, AI assistants, and external
apps receive identical standardized seat pitch, window alignment, wing/exit rows, facing direction,
and 4-top conference table coordinates.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from ..schemas import (
    CabinClass,
    CabinZone,
    SeatCell,
    SeatFeature,
    SeatMapGrid,
    SourceRef,
    TransportMeta,
    WindowAlignment,
    utc_now_iso,
)

AircraftModelCode = Literal["A321neo", "B787-9", "B737-MAX8", "E175"]
TrainModelCode = Literal["ACELA", "REGIONAL", "SUPERLINER"]


@dataclass(frozen=True)
class ParsedTripInput:
    vehicle_type: Literal["aircraft", "train"]
    carrier_code: str
    carrier_name: str
    trip_number: str
    model_code: str
    route_label: str
    base_price: float
    quiet_car: bool = False


_FLIGHT_CATALOG: dict[tuple[str, str], tuple[str, AircraftModelCode, str, float]] = {
    ("DL", "402"): ("Delta Air Lines", "B737-MAX8", "ATL → AUS", 198.0),
    ("UA", "1182"): ("United Airlines", "A321neo", "DEN → IAD", 214.0),
    ("UA", "1422"): ("United Airlines", "B737-MAX8", "AUS → DEN", 154.0),
    ("B6", "418"): ("JetBlue", "A321neo", "AUS → JFK", 189.0),
    ("BA", "190"): ("British Airways", "B787-9", "AUS → LHR", 642.0),
    ("AA", "100"): ("American Airlines", "B787-9", "JFK → LHR", 685.0),
    ("AA", "3510"): ("American Eagle", "E175", "AUS → ORD", 172.0),
    ("WN", "412"): ("Southwest Airlines", "B737-MAX8", "AUS → DAL", 118.0),
    ("AS", "720"): ("Alaska Airlines", "B737-MAX8", "SEA → AUS", 176.0),
    ("LH", "401"): ("Lufthansa", "B787-9", "JFK → FRA", 712.0),
}

_AIRLINE_NAMES: dict[str, str] = {
    "DL": "Delta Air Lines",
    "UA": "United Airlines",
    "B6": "JetBlue",
    "BA": "British Airways",
    "AA": "American Airlines",
    "WN": "Southwest Airlines",
    "AS": "Alaska Airlines",
    "LH": "Lufthansa",
    "F9": "Frontier Airlines",
    "NK": "Spirit Airlines",
    "AC": "Air Canada",
}

_TRAIN_CATALOG: dict[str, tuple[str, TrainModelCode, str, float, bool]] = {
    "2154": ("Amtrak Acela", "ACELA", "WAS → NYP", 129.0, True),
    "2150": ("Amtrak Acela", "ACELA", "WAS → BOS", 142.0, True),
    "172": ("Amtrak Northeast Regional", "REGIONAL", "WAS → BOS", 76.0, False),
    "174": ("Amtrak Northeast Regional", "REGIONAL", "WAS → BOS", 78.0, False),
    "22": ("Amtrak Texas Eagle", "SUPERLINER", "AUS → CHI", 112.0, False),
    "21": ("Amtrak Texas Eagle", "SUPERLINER", "CHI → AUS", 112.0, False),
}

_FLIGHT_RE = re.compile(r"^\s*(?:flight\s+)?([A-Z]{2}|B6|F9|9E)\s*[-#]?\s*(\d{1,4})\s*$", re.I)
_TRAIN_RE = re.compile(
    r"^\s*(?:amtrak\s+)?(acela|ne\s+regional|northeast\s+regional|regional|texas\s+eagle|superliner|amtrak)\s*#?\s*(\d{1,4})\s*$",
    re.I,
)


def _hash_u32(s: str) -> int:
    h = 2166136261
    for ch in s:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def _mulberry32(seed: int):
    state = seed & 0xFFFFFFFF

    def next_float() -> float:
        nonlocal state
        state = (state + 0x6D2B79F5) & 0xFFFFFFFF
        t = ((state ^ (state >> 15)) * (1 | state)) & 0xFFFFFFFF
        t = (t + (((t ^ (t >> 7)) * (61 | t)) & 0xFFFFFFFF)) ^ t
        t &= 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0

    return next_float


def _infer_aircraft_model(carrier_code: str, trip_number: str) -> AircraftModelCode:
    num = int(trip_number) if trip_number.isdigit() else 0
    if carrier_code in ("BA", "LH", "VS") or num in (100, 190, 401):
        return "B787-9"
    if num >= 3000:
        return "E175"
    if carrier_code in ("B6", "NK", "F9") or num % 3 == 0:
        return "A321neo"
    return "B737-MAX8"


def parse_flight_input(raw: str) -> ParsedTripInput | None:
    """Parse flight designators like 'DL402', 'UA 1182', 'B6 418', or 'Flight AA100'."""
    m = _FLIGHT_RE.match(raw)
    if not m:
        return None
    carrier = m.group(1).upper()
    number = str(int(m.group(2)))
    if carrier not in _AIRLINE_NAMES:
        return None
    hit = _FLIGHT_CATALOG.get((carrier, number))
    if hit:
        name, model, route, price = hit
    else:
        name = _AIRLINE_NAMES[carrier]
        model = _infer_aircraft_model(carrier, number)
        route = f"{carrier} Scheduled Route"
        price = 620.0 if model == "B787-9" else (185.0 if model == "A321neo" else (168.0 if model == "E175" else 179.0))
    return ParsedTripInput(
        vehicle_type="aircraft",
        carrier_code=carrier,
        carrier_name=name,
        trip_number=number,
        model_code=model,
        route_label=route,
        base_price=price,
    )


def parse_train_input(raw: str) -> ParsedTripInput | None:
    """Parse rail trip identifiers like 'Acela 2154', 'NE Regional 172', or 'Texas Eagle 22'."""
    m = _TRAIN_RE.match(raw)
    if not m:
        return None
    service = re.sub(r"\s+", " ", m.group(1).strip().lower())
    number = str(int(m.group(2)))
    hit = _TRAIN_CATALOG.get(number)
    if hit:
        name, model, route, price, quiet = hit
        carrier_code = "ACELA" if model == "ACELA" else "AMTK"
    else:
        if "acela" in service:
            name, model, route, price, quiet, carrier_code = "Amtrak Acela", "ACELA", "WAS → NYP", 129.0, True, "ACELA"
        elif "superliner" in service or "eagle" in service:
            name, model, route, price, quiet, carrier_code = "Amtrak Superliner", "SUPERLINER", "AUS → CHI", 112.0, False, "AMTK"
        else:
            name, model, route, price, quiet, carrier_code = "Amtrak Northeast Regional", "REGIONAL", "WAS → BOS", 78.0, False, "AMTK"
    return ParsedTripInput(
        vehicle_type="train",
        carrier_code=carrier_code,
        carrier_name=name,
        trip_number=number,
        model_code=model,
        route_label=route,
        base_price=price,
        quiet_car=quiet,
    )


def build_aircraft_seat_map(
    *,
    grid_id: str,
    model_code: AircraftModelCode,
    operator: str,
    route_label: str,
    base_price: float,
    source: SourceRef,
) -> SeatMapGrid:
    """Build standardized aircraft cabin SeatMapGrid matching sightline-xr/shared/transportData.ts."""
    rand = _mulberry32(_hash_u32(grid_id))
    cells: list[SeatCell] = []

    is_wide = model_code == "B787-9"
    is_e175 = model_code == "E175"
    is_max8 = model_code == "B737-MAX8"

    row_count = 12 if (is_wide or is_e175) else 14
    col_letters = (
        ["A", "B", "C", "", "D", "E", "F", "", "G", "H", "J"]
        if is_wide
        else (["A", "B", "", "C", "D"] if is_e175 else ["A", "B", "C", "", "D", "E", "F"])
    )
    wing_range: tuple[int, int] = (4, 9) if is_wide else ((4, 8) if is_e175 else (5, 10))
    exit_rows = [6] if (is_wide or is_e175) else [7]
    lavatory_rows = [row_count - 1]
    galley_rows = [0]
    first_end = 1 if is_e175 else 2
    extra_start = first_end + 1
    extra_end = 3 if is_e175 else 4

    cabin_zones = [
        CabinZone(label="Business Class (1-2-1)" if is_wide else "First Class (2-2)", start_row=0, end_row=first_end),
        CabinZone(label="Extra Legroom", start_row=extra_start, end_row=extra_end),
        CabinZone(
            label="Economy (3-3-3)" if is_wide else ("Main Cabin (2-2)" if is_e175 else "Economy (3-3)"),
            start_row=extra_end + 1,
            end_row=row_count - 1,
        ),
    ]

    model_names: dict[AircraftModelCode, str] = {
        "A321neo": "Airbus A321neo",
        "B787-9": "Boeing 787-9 Dreamliner",
        "B737-MAX8": "Boeing 737 MAX 8",
        "E175": "Embraer E175",
    }
    wall_rows = {5} if model_code in ("A321neo", "B787-9") else ({8} if is_max8 else {4})
    limited_recline_rows = {6, row_count - 1} if is_max8 else {row_count - 1}

    for r in range(row_count):
        row_label = str(r + 1)
        is_premium_front = r <= first_end
        is_extra = extra_start <= r <= extra_end
        is_exit = r in exit_rows
        is_over_wing = wing_range[0] <= r <= wing_range[1]
        is_near_lav = abs(r - lavatory_rows[0]) <= 1
        is_limited_recline = r in limited_recline_rows

        if is_premium_front and is_wide:
            row_letters = ["A", "", "", "", "D", "", "F", "", "", "", "J"]
        elif is_premium_front and not is_e175:
            row_letters = ["A", "", "C", "", "D", "", "F"]
        else:
            row_letters = col_letters

        seat_num = 1
        for c, letter in enumerate(row_letters):
            if not letter:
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
            seat_label = f"{row_label}{letter}"
            is_window = c == 0 or c == len(row_letters) - 1
            left_adj = row_letters[c - 1] if c > 0 else ""
            right_adj = row_letters[c + 1] if c < len(row_letters) - 1 else ""
            is_aisle = not is_window and (not left_adj or not right_adj)
            is_middle = not is_window and not is_aisle

            features: list[SeatFeature] = ["power_outlet"]
            if is_window:
                features.append("window")
            if is_aisle:
                features.append("aisle")
            if is_middle:
                features.append("middle")
            if is_exit:
                features.append("exit_row")
            if is_over_wing:
                features.append("over_wing")
            if r == 0 or r == extra_start:
                features.append("bulkhead")
            if is_limited_recline:
                features.append("limited_recline")
            if is_near_lav:
                features.append("near_lavatory")

            if is_window:
                alignment: WindowAlignment = "wall" if r in wall_rows else ("partial" if is_over_wing and r == wing_range[0] else "aligned")
            elif is_middle:
                alignment = "middle"
            else:
                alignment = "aisle"

            cabin_class: CabinClass = (
                ("business" if is_wide else "first") if is_premium_front else ("extra_legroom" if (is_extra or is_exit) else "economy")
            )
            pitch = (44 if is_wide else 38) if is_premium_front else (36 if is_exit else (34 if is_extra else (30 if is_max8 else 31)))
            mult = (3.2 if is_wide else 2.1) if is_premium_front else (1.28 if (is_extra or is_exit) else 1.0)
            price = float(round(base_price * mult))

            taken = rand() < 0.44
            if (
                (r == 1 and is_window)
                or (r == 3 and (is_window or is_aisle))
                or (r in wall_rows and is_window)
                or (is_exit and is_window)
                or (r == wing_range[0] + 1 and is_window)
            ):
                taken = False

            cells.append(
                SeatCell(
                    id=seat_label,
                    row_label=row_label,
                    row_index=r,
                    col_index=c,
                    seat_number=num,
                    seat_label=seat_label,
                    state="taken" if taken else "open",
                    kind="premium" if (is_premium_front or is_extra or is_exit) else "standard",
                    price=price,
                    section=("Business" if is_wide else "First") if is_premium_front else ("Extra Legroom" if is_extra else "Economy"),
                    cabin_class=cabin_class,
                    pitch_inches=pitch,
                    window_alignment=alignment,
                    facing="forward",
                    features=features,
                )
            )

    return SeatMapGrid(
        id=grid_id,
        rows=row_count,
        cols=len(col_letters),
        screen_label=f"NOSE · {model_code} ({route_label})",
        venue_template="aircraft",
        cells=cells,
        source=source,
        transport_meta=TransportMeta(
            vehicle_type="aircraft",
            model_code=model_code,
            model_name=model_names[model_code],
            operator=operator,
            route_label=route_label,
            wing_row_range=wing_range,
            exit_rows=exit_rows,
            lavatory_rows=lavatory_rows,
            galley_rows=galley_rows,
            column_letters=col_letters,
            cabin_zones=cabin_zones,
        ),
    )


def build_train_seat_map(
    *,
    grid_id: str,
    model_code: TrainModelCode,
    operator: str,
    route_label: str,
    base_price: float,
    quiet_car: bool,
    source: SourceRef,
) -> SeatMapGrid:
    """Build standardized railcar SeatMapGrid matching sightline-xr/shared/transportData.ts."""
    rand = _mulberry32(_hash_u32(grid_id))
    cells: list[SeatCell] = []
    row_count = 10 if model_code == "SUPERLINER" else 12
    col_letters = ["A", "B", "", "C", "D"]
    is_acela = model_code == "ACELA"
    is_super = model_code == "SUPERLINER"

    table_pairs: list[tuple[int, int]] = [(3, 4), (7, 8)] if is_acela else ([(4, 5)] if is_super else [(5, 6)])
    backward_rows = {3, 7, 9, 10, 11} if is_acela else ({4, 8, 9} if is_super else {5})
    wall_pillars = {2, 6} if is_acela else ({3} if is_super else {4})

    model_names: dict[TrainModelCode, str] = {
        "ACELA": "Amtrak Acela (Quiet Car)" if quiet_car else "Amtrak Acela Coach",
        "SUPERLINER": "Amtrak Superliner Upper Coach",
        "REGIONAL": "Amtrak Northeast Regional Coach",
    }
    zone_label = (
        "Quiet Car · 2-2 Coach"
        if quiet_car
        else ("Panoramic Upper Coach (42\" Pitch)" if is_super else "Reserved Coach (2-2)")
    )

    for r in range(row_count):
        row_label = str(r + 1)
        is_table = any(r == a or r == b for a, b in table_pairs)
        is_backward = r in backward_rows
        has_pillar = r in wall_pillars
        seat_num = 1
        for c, letter in enumerate(col_letters):
            if not letter:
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
            seat_label = f"{row_label}{letter}"
            is_window = c in (0, 4)
            features: list[SeatFeature] = ["power_outlet"]
            if is_window:
                features.append("window")
            else:
                features.append("aisle")
            if is_table:
                features.append("table")
            if quiet_car:
                features.append("quiet_car")
            if r == 0:
                features.append("bulkhead")

            alignment: WindowAlignment = ("wall" if has_pillar else "aligned") if is_window else "aisle"
            pitch = 42 if is_super else (44 if is_table else (39 if is_acela else 38))
            taken = rand() < 0.36
            if (
                (r in table_pairs[0] and is_window)
                or (has_pillar and is_window)
                or (r == 1 and is_window)
            ):
                taken = False

            cells.append(
                SeatCell(
                    id=seat_label,
                    row_label=row_label,
                    row_index=r,
                    col_index=c,
                    seat_number=num,
                    seat_label=seat_label,
                    state="taken" if taken else "open",
                    kind="premium" if (is_table or is_super) else "standard",
                    price=float(round(base_price * 1.15)) if is_table else float(round(base_price)),
                    section="Quiet Car" if quiet_car else "Coach",
                    cabin_class="quiet_car" if quiet_car else ("extra_legroom" if is_table else "economy"),
                    pitch_inches=pitch,
                    window_alignment=alignment,
                    facing="backward" if is_backward else "forward",
                    features=features,
                )
            )

    return SeatMapGrid(
        id=grid_id,
        rows=row_count,
        cols=len(col_letters),
        screen_label=f"DIRECTION OF TRAVEL · {model_code} ({route_label})",
        venue_template="train",
        cells=cells,
        source=source,
        transport_meta=TransportMeta(
            vehicle_type="train",
            model_code=model_code,
            model_name=model_names[model_code],
            operator=operator,
            route_label=route_label,
            table_row_pairs=table_pairs,
            quiet_car=quiet_car,
            column_letters=col_letters,
            cabin_zones=[CabinZone(label=zone_label, start_row=0, end_row=row_count - 1)],
        ),
    )


async def fetch_amtraker_train_status(
    train_number: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Optional read-only Amtraker v3 lookup (disabled by default unless explicitly opted in)."""
    num = re.sub(r"[^0-9]", "", train_number)
    if not num:
        return None
    endpoint = f"https://api-v3.amtraker.com/v3/trains/{num}"
    own = client is None
    http = client or httpx.AsyncClient(timeout=6.0)
    try:
        res = await http.get(endpoint, headers={"Accept": "application/json", "User-Agent": "BucketSeat-MCP/0.2"})
        res.raise_for_status()
        payload = res.json()
    finally:
        if own:
            await http.aclose()

    trains = payload.get(num) if isinstance(payload, dict) else None
    if not isinstance(trains, list) or not trains:
        return None
    first = trains[0]
    if not isinstance(first, dict):
        return None
    orig = first.get("origCode") or first.get("origName")
    dest = first.get("destCode") or first.get("destName")
    return {
        "routeLabel": f"{orig} → {dest}" if orig and dest else None,
        "trainState": first.get("trainState"),
        "routeName": first.get("routeName"),
        "heading": first.get("heading"),
        "checkedAt": utc_now_iso(),
        "sourceUrl": endpoint,
    }


def live_amtraker_enabled() -> bool:
    return os.getenv("BUCKETSEAT_ENABLE_LIVE_AMTRAKER", "").strip().lower() in ("1", "true", "yes")
