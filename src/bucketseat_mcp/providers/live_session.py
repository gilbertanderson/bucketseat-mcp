"""Hybrid Playwright headless + Chrome CDP (`connect_over_cdp`) live seat-map session runner.

Supports two ways of holding an active ticketing session:
1. `chrome_cdp`: attaches to the user's own Chrome (`--remote-debugging-port=9222`) via
   `BUCKETSEAT_CDP_URL` so existing authenticated sessions on Atom, Fandango, Ticketmaster,
   or StubHub are reused directly.
2. `playwright_session`: launches a read-only headless Chromium context, intercepts seat-map
   XHR/GraphQL JSON responses, and falls back to reading interactive ARIA/DOM seat buttons.

Policy: Never attempts to solve, wait out, or bypass CAPTCHAs or anti-bot walls. If a site
presents one, stops immediately and returns `captcha_blocked` with the direct booking URL.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from ..schemas import SeatMapGrid, SourceRef, utc_now_iso
from .browser_extractors import (
    DomSeatDescriptor,
    detect_bot_gate,
    extract_seat_map_from_dom_seats,
    extract_seat_map_from_json,
)
from .url_router import ParsedTicketingUrl

_SEAT_API_HINT_KEYWORDS = ("seat", "seating", "chart", "inventory", "listing", "offer", "manifest", "auditorium")

_DOM_SEAT_SCRAPE_JS = """() => {
  const nodes = Array.from(document.querySelectorAll(
    'button[aria-label*="seat" i], [role="button"][aria-label*="seat" i], [data-seat-id], [data-row][data-seat], svg [aria-label*="Row" i]'
  ));
  return nodes.slice(0, 400).map((el) => ({
    label: el.getAttribute('aria-label') || el.getAttribute('title') || el.textContent?.trim() || '',
    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.classList.contains('taken') || el.classList.contains('sold')),
    row: el.getAttribute('data-row'),
    seat: el.getAttribute('data-seat') || el.getAttribute('data-seat-number'),
    status: el.getAttribute('data-status') || el.getAttribute('data-state'),
  }));
}"""


@dataclass
class LiveSessionResult:
    grid: SeatMapGrid | None
    title: str
    venue_name: str
    transport: str
    bot_gate_reason: str | None = None
    note: str | None = None


async def capture_live_seat_map(
    parsed: ParsedTicketingUrl,
    *,
    use_cdp: bool = False,
    cdp_url: str | None = None,
    timeout_ms: int = 15_000,
) -> LiveSessionResult:
    """Capture live seat availability from an interactive ticketing URL via Chrome CDP or Playwright."""
    from playwright.async_api import async_playwright

    captured_payloads: list[dict[str, Any]] = []
    main_status: int | None = None
    transport = "chrome_cdp" if use_cdp else "playwright_session"

    async with async_playwright() as p:
        browser = None
        close_browser = False
        page = None
        close_page = False

        try:
            if use_cdp:
                endpoint = cdp_url or os.getenv("BUCKETSEAT_CDP_URL", "http://127.0.0.1:9222")
                browser = await p.chromium.connect_over_cdp(endpoint, timeout=min(timeout_ms, 8000))
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                # Reuse an already-open tab on the exact URL if the user already loaded it in Chrome!
                for existing in context.pages:
                    if existing.url.startswith(parsed.url.split("?")[0]):
                        page = existing
                        break
                if page is None:
                    page = await context.new_page()
                    close_page = True
            else:
                exec_path = os.getenv("CHROME_PATH") or None
                browser = await p.chromium.launch(headless=True, executable_path=exec_path)
                close_browser = True
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 900},
                    user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                )
                page = await context.new_page()
                close_page = True

            async def on_response(resp: Any) -> None:
                try:
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "json" not in ct:
                        return
                    u = resp.url.lower()
                    if not any(k in u for k in _SEAT_API_HINT_KEYWORDS):
                        return
                    data = await resp.json()
                    if isinstance(data, dict):
                        captured_payloads.append(data)
                except Exception:
                    return

            page.on("response", on_response)

            if close_page or not page.url.startswith(parsed.url.split("?")[0]):
                resp = await page.goto(parsed.url, wait_until="domcontentloaded", timeout=timeout_ms)
                main_status = resp.status if resp else None
                await page.wait_for_timeout(2200)

            title = (await page.title()) or parsed.provider_name
            body_text = await page.evaluate("() => (document.body?.innerText || '').slice(0, 4000)")

            gate = detect_bot_gate(main_status, title, body_text)
            if gate:
                return LiveSessionResult(
                    grid=None,
                    title=title,
                    venue_name=parsed.provider_name,
                    transport=transport,
                    bot_gate_reason=gate,
                )

            source = SourceRef(
                provider_id=parsed.provider_id,
                label=parsed.provider_name.split()[0],
                full_name=parsed.provider_name,
                supplied=["live seat map", "open seat count"],
                tier="seat_map",
                checked_at=utc_now_iso(),
                from_cache=False,
                source_url=parsed.url,
                price_basis="unknown",
                transport=transport,  # type: ignore[arg-type]
            )

            # 1. Prefer structured XHR/GraphQL seat-map JSON captured during page load
            for payload in captured_payloads:
                grid = extract_seat_map_from_json(
                    payload,
                    provider_id=parsed.provider_id,
                    source=source,
                    venue_template=parsed.venue_template,
                )
                if grid:
                    return LiveSessionResult(
                        grid=grid,
                        title=title,
                        venue_name=parsed.provider_name,
                        transport=transport,
                        note=f"Extracted from live XHR JSON ({len(captured_payloads)} seat payloads intercepted).",
                    )

            # 2. Fall back to interactive DOM/ARIA seat buttons on the rendered seat map
            raw_dom = await page.evaluate(_DOM_SEAT_SCRAPE_JS)
            descriptors = [
                DomSeatDescriptor(
                    label=str(item.get("label") or ""),
                    disabled=bool(item.get("disabled")),
                    row=item.get("row"),
                    seat=item.get("seat"),
                    status=item.get("status"),
                )
                for item in (raw_dom or [])
            ]
            grid = extract_seat_map_from_dom_seats(
                descriptors,
                provider_id=parsed.provider_id,
                source=source,
                venue_template=parsed.venue_template,
            )
            if grid:
                return LiveSessionResult(
                    grid=grid,
                    title=title,
                    venue_name=parsed.provider_name,
                    transport=transport,
                    note=f"Extracted from {len(descriptors)} interactive DOM seat elements.",
                )

            return LiveSessionResult(
                grid=None,
                title=title,
                venue_name=parsed.provider_name,
                transport=transport,
                note="Page loaded cleanly, but no interactive seat map was active yet (select a showtime first or open it in Chrome CDP).",
            )
        finally:
            if close_page and page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if close_browser and browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass
