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
    "duffel",
    "airlabs",
    "amtrak_gtfs",
    "amtraker",
    "demo",
    "bucketseat_estimate",
]

Category = Literal["movie", "concert", "live_theater", "sports", "flight", "train"]
VenueTemplate = Literal["cinema", "hall", "arena", "stadium", "aircraft", "train"]
SourceTier = Literal["seat_map", "listing_inventory", "status_only", "metadata", "derived"]
AvailabilityStatus = Literal["plenty", "limited", "almost_gone", "sold_out", "unverified"]
PriceBasis = Literal["all_in", "face_value", "unknown"]
IntegrationTransport = Literal["mcp", "api", "playwright_session", "chrome_cdp", "demo"]
SeatCellState = Literal["open", "taken", "blocked", "aisle"]
SeatCellKind = Literal["standard", "premium", "recliner", "wheelchair", "companion"]
CabinClass = Literal["first", "business", "extra_legroom", "economy", "quiet_car"]
WindowAlignment = Literal["aligned", "partial", "wall", "aisle", "middle"]
SeatFeature = Literal[
    "window",
    "aisle",
    "middle",
    "exit_row",
    "over_wing",
    "bulkhead",
    "limited_recline",
    "table",
    "quiet_car",
    "near_lavatory",
    "near_galley",
    "power_outlet",
]
SessionMode = Literal["auto", "api_only", "playwright", "cdp"]
InspectOutcome = Literal["ok", "cached", "captcha_blocked", "session_required", "degraded", "denied"]
ResolveInputKind = Literal["ticketing_url", "flight_number", "train_number", "demo_uri", "search_query", "unsupported"]


class CamelModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class CabinZone(CamelModel):
    label: str
    start_row: int = Field(ge=0, alias="startRow")
    end_row: int = Field(ge=0, alias="endRow")


class TransportMeta(CamelModel):
    vehicle_type: Literal["aircraft", "train"] = Field(alias="vehicleType")
    model_code: str = Field(alias="modelCode")
    model_name: str = Field(alias="modelName")
    operator: str
    route_label: str = Field(alias="routeLabel")
    wing_row_range: tuple[int, int] | None = Field(default=None, alias="wingRowRange")
    exit_rows: list[int] | None = Field(default=None, alias="exitRows")
    lavatory_rows: list[int] | None = Field(default=None, alias="lavatoryRows")
    galley_rows: list[int] | None = Field(default=None, alias="galleyRows")
    table_row_pairs: list[tuple[int, int]] | None = Field(default=None, alias="tableRowPairs")
    quiet_car: bool | None = Field(default=None, alias="quietCar")
    column_letters: list[str] | None = Field(default=None, alias="columnLetters")
    cabin_zones: list[CabinZone] | None = Field(default=None, alias="cabinZones")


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
    seat_label: str | None = Field(default=None, alias="seatLabel")
    cabin_class: CabinClass | None = Field(default=None, alias="cabinClass")
    pitch_inches: int | None = Field(default=None, ge=0, alias="pitchInches")
    window_alignment: WindowAlignment | None = Field(default=None, alias="windowAlignment")
    facing: Literal["forward", "backward"] | None = None
    features: list[SeatFeature] | None = None


class SeatMapGrid(CamelModel):
    id: str
    rows: int = Field(ge=1)
    cols: int = Field(ge=1)
    screen_label: str = Field(default="SCREEN", alias="screenLabel")
    venue_template: VenueTemplate = Field(default="cinema", alias="venueTemplate")
    cells: list[SeatCell]
    source: SourceRef
    transport_meta: TransportMeta | None = Field(default=None, alias="transportMeta")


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


class SectionOfferSummary(CamelModel):
    section: str
    level: str
    min_price: float = Field(ge=0, alias="minPrice")
    sightline_score: int = Field(ge=0, le=100, alias="sightlineScore")
    best_row: int = Field(ge=0, alias="bestRow")
    available_count: int = Field(ge=0, alias="availableCount")
    badge: Literal["Amazing", "Best Value", "Low"] | None = None


class TransportCabinSpec(CamelModel):
    outcome: InspectOutcome
    vehicle_type: Literal["aircraft", "train"] = Field(alias="vehicleType")
    carrier_code: str = Field(alias="carrierCode")
    carrier_name: str = Field(alias="carrierName")
    trip_number: str = Field(alias="tripNumber")
    route_label: str = Field(alias="routeLabel")
    model_code: str = Field(alias="modelCode")
    model_name: str = Field(alias="modelName")
    departure_date: str | None = Field(default=None, alias="departureDate")
    seat_map: SeatMapGrid | None = Field(default=None, alias="seatMap")
    seat_summary: SeatQualitySummary | None = Field(default=None, alias="seatSummary")
    booking_url: str = Field(alias="bookingUrl")
    checked_at: str = Field(default_factory=utc_now_iso, alias="checkedAt")
    from_cache: bool = Field(default=False, alias="fromCache")
    message: str | None = None
    budget: BudgetSnapshot | None = None


class PublicEventSummary(CamelModel):
    id: str
    category: Category
    title: str
    subtitle: str | None = None
    venue_name: str = Field(alias="venueName")
    venue_template: VenueTemplate = Field(alias="venueTemplate")
    city: str
    state: str
    postal_code: str = Field(alias="postalCode")
    starts_at_local: str = Field(alias="startsAtLocal")
    date_key: str = Field(alias="dateKey")
    provider_id: ProviderId = Field(alias="providerId")
    provider_name: str = Field(alias="providerName")
    status: AvailabilityStatus
    min_price: float | None = Field(default=None, alias="minPrice")
    max_price: float | None = Field(default=None, alias="maxPrice")
    price_basis: PriceBasis = Field(default="unknown", alias="priceBasis")
    booking_url: str = Field(alias="bookingUrl")
    format_tags: list[str] = Field(default_factory=list, alias="formatTags")
    source: SourceRef
    seat_map: SeatMapGrid | None = Field(default=None, alias="seatMap")
    seat_summary: SeatQualitySummary | None = Field(default=None, alias="seatSummary")
    section_summaries: list[SectionOfferSummary] = Field(default_factory=list, alias="sectionSummaries")


class PublicEventSearchResult(CamelModel):
    outcome: InspectOutcome
    query: str
    category: Literal["all", "movie", "concert", "live_theater", "sports", "flight", "train"]
    postal_code: str = Field(alias="postalCode")
    date: str | None = None
    total: int = Field(ge=0)
    events: list[PublicEventSummary] = Field(default_factory=list)
    checked_at: str = Field(default_factory=utc_now_iso, alias="checkedAt")
    from_cache: bool = Field(default=False, alias="fromCache")
    message: str | None = None
    budget: BudgetSnapshot | None = None


class ResolvedTarget(CamelModel):
    outcome: InspectOutcome
    input_kind: ResolveInputKind = Field(alias="inputKind")
    raw_input: str = Field(alias="rawInput")
    category: Category | None = None
    venue_template: VenueTemplate | None = Field(default=None, alias="venueTemplate")
    provider_id: ProviderId = Field(alias="providerId")
    provider_name: str = Field(alias="providerName")
    transport: IntegrationTransport
    title: str
    venue_name: str = Field(alias="venueName")
    booking_url: str | None = Field(default=None, alias="bookingUrl")
    event_id: str | None = Field(default=None, alias="eventId")
    requested_sections: list[str] = Field(default_factory=list, alias="requestedSections")
    requested_rows: list[str] = Field(default_factory=list, alias="requestedRows")
    requested_quantity: int | None = Field(default=None, alias="requestedQuantity")
    resolved_section: str | None = Field(default=None, alias="resolvedSection")
    carrier_code: str | None = Field(default=None, alias="carrierCode")
    trip_number: str | None = Field(default=None, alias="tripNumber")
    status: AvailabilityStatus = "unverified"
    seat_map: SeatMapGrid | None = Field(default=None, alias="seatMap")
    seat_summary: SeatQualitySummary | None = Field(default=None, alias="seatSummary")
    best_seat_optics: OpticalMetrics | None = Field(default=None, alias="bestSeatOptics")
    section_summaries: list[SectionOfferSummary] = Field(default_factory=list, alias="sectionSummaries")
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
        "TransportMeta": TransportMeta.model_json_schema(by_alias=True),
        "TransportCabinSpec": TransportCabinSpec.model_json_schema(by_alias=True),
        "SectionOfferSummary": SectionOfferSummary.model_json_schema(by_alias=True),
        "PublicEventSummary": PublicEventSummary.model_json_schema(by_alias=True),
        "PublicEventSearchResult": PublicEventSearchResult.model_json_schema(by_alias=True),
        "ResolvedTarget": ResolvedTarget.model_json_schema(by_alias=True),
    }
