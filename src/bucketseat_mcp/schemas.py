"""Canonical Pydantic v2 & JSON Schema contracts matching BucketSeat's TypeScript schema.

Every field uses camelCase aliases (`model_dump(by_alias=True)`) so outputs drop directly
into BucketSeat's React / Three.js / WebXR frontend without translation glue, while
Python callers enjoy idiomatic snake_case attributes and strict validation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


ProviderId = Literal[
    "alamo",
    "amc",
    "atom",
    "fandango",
    "cinemark",
    "seatgeek",
    "ticketmaster",
    "stubhub",
    "demo",
    "bucketseat_estimate",
]

VenueTemplate = Literal["cinema", "hall", "arena", "stadium"]
SourceTier = Literal["seat_map", "listing_inventory", "status_only", "metadata", "derived"]
AvailabilityStatus = Literal["plenty", "limited", "almost_gone", "sold_out", "unverified"]
PriceBasis = Literal["all_in", "face_value", "unknown"]
IntegrationTransport = Literal["mcp", "api", "playwright_session", "chrome_cdp", "demo"]
SeatCellState = Literal["open", "taken", "blocked", "aisle"]
SeatCellKind = Literal["standard", "premium", "recliner", "wheelchair", "companion"]
SessionMode = Literal["auto", "api_only", "playwright", "cdp"]
InspectOutcome = Literal["ok", "cached", "captcha_blocked", "session_required", "degraded", "denied"]


class CamelModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class SourceRef(CamelModel):
    provider_id: ProviderId = Field(alias="providerId")
    label: str
    full_name: str = Field(alias="fullName")
    supplied: list[str]
    tier: SourceTier
    checked_at: str = Field(default_factory=utc_now_iso, alias="checkedAt")
    from_cache: bool = Field(default=False, alias="fromCache")
    source_url: str | None = Field(default=None, alias="sourceUrl")
    price_basis: PriceBasis | None = Field(default=None, alias="priceBasis")
    attribution_text: str | None = Field(default=None, alias="attributionText")
    transport: IntegrationTransport = "mcp"


class SeatCell(CamelModel):
    id: str
    row_label: str = Field(alias="rowLabel")
    row_index: int = Field(ge=0, alias="rowIndex")
    col_index: int = Field(ge=0, alias="colIndex")
    seat_number: int | None = Field(default=None, alias="seatNumber")
    state: SeatCellState
    kind: SeatCellKind = "standard"
    price: float | None = Field(default=None, ge=0)
    section: str | None = None


class SeatMapGrid(CamelModel):
    id: str
    rows: int = Field(ge=1)
    cols: int = Field(ge=1)
    screen_label: str = Field(default="SCREEN", alias="screenLabel")
    venue_template: VenueTemplate = Field(default="cinema", alias="venueTemplate")
    cells: list[SeatCell]
    source: SourceRef


class OpticalMetrics(CamelModel):
    screen_fov_deg: int = Field(alias="screenFovDeg")
    neck_pitch_deg: int = Field(alias="neckPitchDeg")
    off_axis_deg: int = Field(alias="offAxisDeg")
    distance_ft: int = Field(alias="distanceFt")
    thx_band: Literal["Optimal", "Good", "Close", "Angled"] = Field(alias="thxBand")


class SeatBlock(CamelModel):
    seat_ids: list[str] = Field(alias="seatIds")
    row_label: str = Field(alias="rowLabel")
    label: str
    score: int = Field(ge=0, le=100)
    reason: str
    is_front_row: bool = Field(alias="isFrontRow")
    is_extreme_side: bool = Field(alias="isExtremeSide")


class SeatQualitySummary(CamelModel):
    total_seats: int = Field(ge=0, alias="totalSeats")
    open_seats: int = Field(ge=0, alias="openSeats")
    usable_open_seats: int = Field(ge=0, alias="usableOpenSeats")
    max_adjacent_run: int = Field(ge=0, alias="maxAdjacentRun")
    blocks_available: int = Field(ge=0, alias="blocksAvailable")
    good_seats_open: int = Field(ge=0, alias="goodSeatsOpen")
    best_block: SeatBlock | None = Field(default=None, alias="bestBlock")
    only_poor_seats_left: bool = Field(alias="onlyPoorSeatsLeft")


class BudgetSnapshot(CamelModel):
    user_id: str = Field(alias="userId")
    role: str
    calls_used: int = Field(alias="callsUsed")
    calls_limit: int = Field(alias="callsLimit")
    browser_sessions_used: int = Field(alias="browserSessionsUsed")
    browser_sessions_limit: int = Field(alias="browserSessionsLimit")
    estimated_cost_usd: float = Field(alias="estimatedCostUsd")
    budget_limit_usd: float = Field(alias="budgetLimitUsd")
    remaining_usd: float = Field(alias="remainingUsd")


class LiveSeatMapResponse(CamelModel):
    outcome: InspectOutcome
    provider_id: ProviderId = Field(alias="providerId")
    provider_name: str = Field(alias="providerName")
    transport: IntegrationTransport
    title: str
    venue_name: str = Field(alias="venueName")
    booking_url: str = Field(alias="bookingUrl")
    status: AvailabilityStatus
    seat_map: SeatMapGrid | None = Field(default=None, alias="seatMap")
    seat_summary: SeatQualitySummary | None = Field(default=None, alias="seatSummary")
    best_seat_optics: OpticalMetrics | None = Field(default=None, alias="bestSeatOptics")
    checked_at: str = Field(default_factory=utc_now_iso, alias="checkedAt")
    from_cache: bool = Field(default=False, alias="fromCache")
    message: str | None = None
    budget: BudgetSnapshot | None = None


class ProviderHealthItem(CamelModel):
    provider_id: ProviderId = Field(alias="providerId")
    circuit_state: Literal["closed", "open", "half_open"] = Field(alias="circuitState")
    failures: int
    last_error: str | None = Field(default=None, alias="lastError")
    supports_direct_api: bool = Field(alias="supportsDirectApi")
    supports_browser_session: bool = Field(alias="supportsBrowserSession")


def export_json_schemas() -> dict[str, dict]:
    """Export JSON Schema (Draft 2020-12) definitions for MCP tools & external validators."""
    return {
        "LiveSeatMapResponse": LiveSeatMapResponse.model_json_schema(by_alias=True),
        "SeatMapGrid": SeatMapGrid.model_json_schema(by_alias=True),
        "SeatQualitySummary": SeatQualitySummary.model_json_schema(by_alias=True),
        "OpticalMetrics": OpticalMetrics.model_json_schema(by_alias=True),
        "BudgetSnapshot": BudgetSnapshot.model_json_schema(by_alias=True),
    }
