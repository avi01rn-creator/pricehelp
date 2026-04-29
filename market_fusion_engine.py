"""
Multi-OTA + Google pricing intelligence engine for short-term rental hosts.

This module is intentionally fail-safe:
- Every external collector returns an empty dataset instead of crashing the run
- Collectors are independent and can be extended or swapped out later
- Pricing logic is separated from collection and normalization
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import re
import statistics
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus, urlencode

from beds24_client import Beds24Client, Beds24Summary, serialize_beds24_summary
from beds24_property_config import select_room_ids_for_guests


LOGGER = logging.getLogger("market_fusion")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


@dataclass
class PricingInput:
    location: str
    checkin: str
    checkout: str
    guests: int
    target_property_type: str
    base_price: float
    max_pages: int = 2
    booked: bool = False
    headless: bool = True
    timeout_ms: int = 45_000
    output_dir: str = "outputs/market_fusion"
    detail_enrichment_limit: int = 12
    geocode_limit: int = 20
    total_units: int = 1
    empty_units: int = 0
    recent_bookings_7d: int = 0
    beds24_token: str | None = None
    beds24_property_ids: list[str] | None = None
    beds24_base_url: str = "https://beds24.com/api/v2"
    beds24_room_ids: list[str] | None = None


@dataclass
class UnifiedListing:
    source: str
    id: str
    title: str
    price: float | None
    rating: float | None
    reviews: int | None
    capacity: int | None
    property_type: str | None
    lat: float | None
    lng: float | None
    url: str | None
    location: str | None = None
    ring: str | None = None
    distance_km: float | None = None
    similarity_score: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class GoogleTrendSignal:
    trend_score: int
    trend_direction: str
    keywords: list[str]


@dataclass
class GoogleMapResult:
    name: str
    rating: float | None
    review_count: int | None
    location: str | None
    url: str | None
    lat: float | None = None
    lng: float | None = None


@dataclass
class MarketMetrics:
    core_count: int
    functional_count: int
    market_count: int
    priced_core_count: int
    priced_functional_count: int
    priced_market_count: int
    priced_total_count: int
    core_median: float | None
    functional_median: float | None
    market_floor: float | None
    market_ceiling: float | None
    ota_breakdown: dict[str, dict[str, float | int | None]]


@dataclass
class PricingDecision:
    suggested_price: int
    confidence: str
    price_range: list[int]
    reason: str
    adjusted_base: float
    vacancy_pressure: str
    booking_velocity: str


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the multi-OTA market fusion engine.")
    parser.add_argument("--location", default="Osaka, Japan")
    parser.add_argument("--checkin", required=True)
    parser.add_argument("--checkout", required=True)
    parser.add_argument("--guests", type=int, default=6)
    parser.add_argument("--target-property-type", default="entire_place")
    parser.add_argument("--base-price", type=float, default=12000)
    parser.add_argument("--max-pages", type=int, default=2)
    parser.add_argument("--booked", action="store_true")
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--timeout-ms", type=int, default=45_000)
    parser.add_argument("--output-dir", default="outputs/market_fusion")
    parser.add_argument("--detail-enrichment-limit", type=int, default=12)
    parser.add_argument("--geocode-limit", type=int, default=20)
    parser.add_argument("--total-units", type=int, default=1)
    parser.add_argument("--empty-units", type=int, default=0)
    parser.add_argument("--recent-bookings-7d", type=int, default=0)
    parser.add_argument("--beds24-token", default=None)
    parser.add_argument("--beds24-properties", default="")
    parser.add_argument("--beds24-base-url", default="https://beds24.com/api/v2")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def normalize_property_type(value: str | None) -> str | None:
    if not value:
        return None
    lowered = value.lower()
    if "hotel" in lowered:
        return "hotel"
    if "ryokan" in lowered:
        return "ryokan"
    if "apartment" in lowered or "entire" in lowered or "unit" in lowered or "home" in lowered:
        return "apartment"
    return lowered.strip()


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value)
    match = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)", text)
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


def safe_int(value: Any) -> int | None:
    number = safe_float(value)
    return int(number) if number is not None else None


def infer_capacity(text: str | None) -> int | None:
    if not text:
        return None
    patterns = [
        r"([0-9]+)\s+guests?",
        r"maximum\s+([0-9]+)\s+people",
        r"sleeps?\s+([0-9]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def infer_price(text: str | None, nights: int | None = None) -> float | None:
    if not text:
        return None
    currency_values = re.findall(r"[¥$€£]\s*[0-9][0-9,]*", text)
    if not currency_values:
        return None
    prices = [safe_float(value) for value in currency_values]
    prices = [value for value in prices if value is not None]
    if not prices:
        return None
    if "night" in text.lower():
        return prices[0]
    multi_night_match = re.search(r"(?:show price breakdown for|for)\s+([0-9]+)\s+nights?", text, flags=re.IGNORECASE)
    if multi_night_match:
        derived_nights = safe_int(multi_night_match.group(1)) or nights
        if derived_nights and derived_nights > 0:
            return round(prices[-1] / derived_nights, 2)
    if nights and nights > 0:
        return round(prices[-1] / nights, 2)
    return prices[0]


def infer_airbnb_nightly_price(text: str | None, nights: int | None = None) -> float | None:
    if not text:
        return None
    patterns = [
        r"¥\s*([0-9][0-9,]*)\s*/\s*night",
        r"¥\s*([0-9][0-9,]*)\s*night",
        r"\$\s*([0-9][0-9,]*)\s*/\s*night",
        r"\$\s*([0-9][0-9,]*)\s*night",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return safe_float(match.group(1))

    multi_night_match = re.search(r"(?:show price breakdown for|for)\s+([0-9]+)\s+nights?", text, flags=re.IGNORECASE)
    if multi_night_match:
        derived_nights = safe_int(multi_night_match.group(1)) or nights
        currency_values = re.findall(r"[¥$€£]\s*[0-9][0-9,]*", text)
        prices = [safe_float(value) for value in currency_values]
        prices = [value for value in prices if value is not None]
        if prices and derived_nights and derived_nights > 0:
            return round(prices[-1] / derived_nights, 2)

    total_match = re.search(r"¥\s*([0-9][0-9,]*)\s+total", text, flags=re.IGNORECASE)
    if not total_match:
        total_match = re.search(r"\$\s*([0-9][0-9,]*)\s+total", text, flags=re.IGNORECASE)
    if total_match and nights and nights > 0:
        total_value = safe_float(total_match.group(1))
        if total_value is not None:
            return round(total_value / nights, 2)
    return None


def infer_airbnb_property_type(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(
        r"(entire (?:home|place|rental unit|apartment|loft|condo)|private room|shared room)",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    return normalize_property_type(match.group(1))


def infer_airbnb_reviews(text: str | None) -> int | None:
    if not text:
        return None
    match = re.search(r"([0-9][0-9,]*)\s+reviews?", text, flags=re.IGNORECASE)
    if not match:
        return None
    return safe_int(match.group(1))


def infer_airbnb_rating(text: str | None) -> float | None:
    if not text:
        return None
    match = re.search(r"\b([0-9]\.[0-9]{1,2})\b", text)
    if not match:
        return None
    return safe_float(match.group(1))


def normalize_listing_url(source: str, href: str | None) -> str | None:
    if not href:
        return None
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if source == "airbnb" and href.startswith("/"):
        return f"https://www.airbnb.com{href}"
    if source == "booking" and href.startswith("/"):
        return f"https://www.booking.com{href}"
    if source == "trip" and href.startswith("/"):
        return f"https://www.trip.com{href}"
    if source == "agoda" and href.startswith("/"):
        return f"https://www.agoda.com{href}"
    if source == "rakuten" and href.startswith("/"):
        return f"https://travel.rakuten.com{href}"
    return None


def normalize_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


def geocode_query_for_record(record: UnifiedListing) -> str | None:
    if record.location:
        return record.location
    title = normalize_text(record.title)
    if not title:
        return None
    match = re.search(r"\b(?:Apartment|Home|Hotel|Room)\s+in\s+(.+)", title, flags=re.IGNORECASE)
    if match:
        return normalize_text(match.group(1))
    return None


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, normalize_text(a).lower(), normalize_text(b).lower()).ratio()


def haversine_km(lat1: float | None, lng1: float | None, lat2: float | None, lng2: float | None) -> float | None:
    if None in {lat1, lng1, lat2, lng2}:
        return None
    radius = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return radius * c


def build_airbnb_url(location: str, checkin: str, checkout: str, guests: int, items_offset: int) -> str:
    return (
        f"https://www.airbnb.com/s/{quote_plus(location)}/homes?"
        f"{urlencode({'check_in': checkin, 'check_out': checkout, 'adults': guests, 'items_offset': items_offset, 'search_type': 'FILTER_CHANGE', 'channel': 'EXPLORE'})}"
    )


def build_booking_url(location: str, checkin: str, checkout: str, guests: int) -> str:
    return (
        "https://www.booking.com/searchresults.html?"
        + urlencode(
            {
                "ss": location,
                "checkin": checkin,
                "checkout": checkout,
                "group_adults": guests,
                "no_rooms": 1,
                "group_children": 0,
            }
        )
    )


def build_agoda_url(location: str, checkin: str, checkout: str, guests: int) -> str:
    return (
        "https://www.agoda.com/search?"
        + urlencode(
            {
                "city": location,
                "checkIn": checkin,
                "checkOut": checkout,
                "rooms": 1,
                "adults": guests,
            }
        )
    )


def build_trip_url(location: str, checkin: str, checkout: str, guests: int) -> str:
    return (
        "https://www.trip.com/hotels/list?"
        + urlencode({"city": location, "checkIn": checkin, "checkOut": checkout, "adult": guests})
    )


def build_rakuten_url(location: str, checkin: str, checkout: str, guests: int) -> str:
    return (
        "https://travel.rakuten.com/"
        + "?" + urlencode({"query": location, "checkin": checkin, "checkout": checkout, "adults": guests})
    )


async def with_retry(coro_factory: Callable[[], Any], attempts: int = 2, delay_seconds: float = 1.5) -> Any:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await coro_factory()
        except Exception as exc:  # pragma: no cover - runtime resilience
            last_error = exc
            LOGGER.warning("Attempt %s/%s failed: %s", attempt, attempts, exc)
            if attempt < attempts:
                await asyncio.sleep(delay_seconds * attempt)
    raise last_error or RuntimeError("Retry exhausted")


async def safe_collect(name: str, collector: Callable[[], Any]) -> list[Any]:
    try:
        result = await with_retry(collector)
        LOGGER.info("%s collector returned %s records.", name, len(result))
        return result
    except Exception as exc:  # pragma: no cover - fail-safe runtime behavior
        LOGGER.exception("%s collector failed. Returning empty dataset. Error: %s", name, exc)
        return []


async def scrape_generic_search_results(
    *,
    source: str,
    build_url: Callable[[int], str],
    input_params: PricingInput,
    property_hint: str,
    link_pattern: str,
    max_pages: int,
) -> list[UnifiedListing]:
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:  # pragma: no cover - dependency/runtime
        raise RuntimeError("Playwright is not installed. Run: pip install -r requirements.txt") from exc

    nights = max(1, (datetime.strptime(input_params.checkout, "%Y-%m-%d") - datetime.strptime(input_params.checkin, "%Y-%m-%d")).days)
    results: dict[str, UnifiedListing] = {}

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=input_params.headless,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            user_agent=DEFAULT_USER_AGENT,
            locale="en-US",
            viewport={"width": 1440, "height": 1800},
            java_script_enabled=True,
        )
        page = await context.new_page()
        page.set_default_timeout(input_params.timeout_ms)

        for page_number in range(max_pages):
            url = build_url(page_number)
            try:
                await page.goto(url, wait_until="domcontentloaded")
                await asyncio.sleep(1.5)
                await page.mouse.wheel(0, 1800)
                await asyncio.sleep(1.2)
            except PlaywrightTimeoutError:
                LOGGER.warning("%s timed out while loading %s", source, url)

            anchors = page.locator(f'a[href*="{link_pattern}"]')
            count = min(await anchors.count(), 80)
            for index in range(count):
                anchor = anchors.nth(index)
                href = await anchor.get_attribute("href")
                text = normalize_text(await anchor.inner_text())
                if source == "airbnb":
                    for xpath in (
                        "xpath=ancestor::*[@itemprop='itemListElement'][1]",
                        "xpath=ancestor::div[@data-testid='card-container'][1]",
                        "xpath=ancestor::div[3]",
                    ):
                        try:
                            card_text = normalize_text(await anchor.locator(xpath).inner_text())
                        except Exception:
                            card_text = ""
                        if len(card_text) > len(text):
                            text = card_text
                            break
                if not href:
                    continue
                full_url = normalize_listing_url(source, href)
                listing_id = full_url or href
                title = text or f"{source} listing {index + 1}"
                if source == "airbnb" and title.lower().startswith("airbnb listing"):
                    title = f"{source} listing {index + 1} {listing_id[-12:]}"
                record = UnifiedListing(
                    source=source,
                    id=listing_id,
                    title=title,
                    price=infer_price(text, nights=nights),
                    rating=safe_float(text) if "rating" in text.lower() or re.search(r"\b\d\.\d\b", text) else None,
                    reviews=safe_int(text) if "review" in text.lower() else None,
                    capacity=infer_capacity(text),
                    property_type=normalize_property_type(property_hint if property_hint in text.lower() else text),
                    lat=None,
                    lng=None,
                    url=full_url,
                    location=input_params.location,
                )
                results.setdefault(record.id, record)

        await context.close()
        await browser.close()

    return list(results.values())


def needs_detail_enrichment(record: UnifiedListing) -> bool:
    return any(
        value is None
        for value in (
            record.price,
            record.capacity,
            record.property_type,
        )
    )


def detail_priority(record: UnifiedListing, target: PricingInput) -> tuple[int, int, float]:
    priced_penalty = 0 if record.price is None else 1
    capacity_gap = abs((record.capacity or target.guests) - target.guests)
    title_similarity = similarity(record.title, target.location)
    return (priced_penalty, capacity_gap, -title_similarity)


async def enrich_listing_details(records: list[UnifiedListing], input_params: PricingInput) -> list[UnifiedListing]:
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise RuntimeError("Playwright is not installed. Run: pip install -r requirements.txt") from exc

    candidates = [record for record in records if record.url and needs_detail_enrichment(record)]
    candidates.sort(key=lambda record: detail_priority(record, input_params))
    selected = candidates[: input_params.detail_enrichment_limit]
    if not selected:
        return records

    nights = max(
        1,
        (
            datetime.strptime(input_params.checkout, "%Y-%m-%d")
            - datetime.strptime(input_params.checkin, "%Y-%m-%d")
        ).days,
    )

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=input_params.headless,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            user_agent=DEFAULT_USER_AGENT,
            locale="en-US",
            viewport={"width": 1440, "height": 1800},
            java_script_enabled=True,
        )
        page = await context.new_page()
        page.set_default_timeout(input_params.timeout_ms)

        for record in selected:
            if not record.url:
                continue
            try:
                await page.goto(record.url, wait_until="domcontentloaded")
                await asyncio.sleep(1.0)
                page_text = normalize_text(await page.locator("body").inner_text())
            except PlaywrightTimeoutError:
                LOGGER.warning("Detail enrichment timed out for %s", record.url)
                continue
            except Exception as exc:
                LOGGER.warning("Detail enrichment failed for %s: %s", record.url, exc)
                continue

            if record.source == "airbnb":
                if record.price is None:
                    record.price = infer_airbnb_nightly_price(page_text, nights=nights) or infer_price(page_text, nights=nights)
                if record.capacity is None:
                    record.capacity = infer_capacity(page_text)
                if record.property_type is None:
                    record.property_type = infer_airbnb_property_type(page_text) or normalize_property_type(page_text)
                if record.reviews is None:
                    record.reviews = infer_airbnb_reviews(page_text)
                if record.rating is None:
                    record.rating = infer_airbnb_rating(page_text)
            else:
                if record.price is None:
                    record.price = infer_price(page_text, nights=nights)
                if record.capacity is None:
                    record.capacity = infer_capacity(page_text)
                if record.property_type is None:
                    record.property_type = normalize_property_type(page_text)
                if record.reviews is None and "review" in page_text.lower():
                    record.reviews = safe_int(page_text)
                if record.rating is None and re.search(r"\b\d\.\d\b", page_text):
                    record.rating = safe_float(page_text)
            record.metadata["detail_enriched"] = True

        await context.close()
        await browser.close()

    return records


def geocode_location_sync(query: str) -> tuple[float | None, float | None]:
    try:
        from geopy.geocoders import Nominatim
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise RuntimeError("geopy is not installed. Run: pip install -r requirements.txt") from exc

    geocoder = Nominatim(user_agent="market-fusion-engine")
    location = geocoder.geocode(query, timeout=10)
    if not location:
        return None, None
    return float(location.latitude), float(location.longitude)


async def geocode_records(records: list[UnifiedListing], input_params: PricingInput) -> tuple[float | None, float | None, list[UnifiedListing]]:
    target_lat = None
    target_lng = None
    try:
        target_lat, target_lng = await asyncio.to_thread(geocode_location_sync, input_params.location)
    except Exception as exc:  # pragma: no cover
        LOGGER.warning("Target geocoding failed for %s: %s", input_params.location, exc)

    candidates = [record for record in records if (record.lat is None or record.lng is None)]
    candidates = [record for record in candidates if geocode_query_for_record(record)]
    candidates = candidates[: input_params.geocode_limit]

    for record in candidates:
        query = geocode_query_for_record(record)
        if not query:
            continue
        try:
            lat, lng = await asyncio.to_thread(geocode_location_sync, query)
        except Exception as exc:  # pragma: no cover
            LOGGER.debug("Geocoding failed for %s: %s", query, exc)
            continue
        if lat is not None and lng is not None:
            record.lat = lat
            record.lng = lng
            record.metadata["geocoded"] = True

    return target_lat, target_lng, records


async def fetch_airbnb(input_params: PricingInput) -> list[UnifiedListing]:
    return await scrape_generic_search_results(
        source="airbnb",
        build_url=lambda page_number: build_airbnb_url(
            input_params.location,
            input_params.checkin,
            input_params.checkout,
            input_params.guests,
            page_number * 20,
        ),
        input_params=input_params,
        property_hint="apartment",
        link_pattern="/rooms/",
        max_pages=input_params.max_pages,
    )


async def fetch_booking(input_params: PricingInput) -> list[UnifiedListing]:
    return await scrape_generic_search_results(
        source="booking",
        build_url=lambda _page_number: build_booking_url(
            input_params.location,
            input_params.checkin,
            input_params.checkout,
            input_params.guests,
        ),
        input_params=input_params,
        property_hint="hotel",
        link_pattern="/hotel/",
        max_pages=1,
    )


async def fetch_agoda(input_params: PricingInput) -> list[UnifiedListing]:
    return await scrape_generic_search_results(
        source="agoda",
        build_url=lambda _page_number: build_agoda_url(
            input_params.location,
            input_params.checkin,
            input_params.checkout,
            input_params.guests,
        ),
        input_params=input_params,
        property_hint="hotel",
        link_pattern="/",
        max_pages=1,
    )


async def fetch_trip(input_params: PricingInput) -> list[UnifiedListing]:
    return await scrape_generic_search_results(
        source="trip",
        build_url=lambda _page_number: build_trip_url(
            input_params.location,
            input_params.checkin,
            input_params.checkout,
            input_params.guests,
        ),
        input_params=input_params,
        property_hint="hotel",
        link_pattern="/hotels/",
        max_pages=1,
    )


async def fetch_rakuten(input_params: PricingInput) -> list[UnifiedListing]:
    return await scrape_generic_search_results(
        source="rakuten",
        build_url=lambda _page_number: build_rakuten_url(
            input_params.location,
            input_params.checkin,
            input_params.checkout,
            input_params.guests,
        ),
        input_params=input_params,
        property_hint="ryokan",
        link_pattern="/",
        max_pages=1,
    )


async def fetch_google_maps_discovery(input_params: PricingInput) -> list[GoogleMapResult]:
    queries = [
        f"hotel near {input_params.location}",
        f"apartment stay {input_params.location}",
        f"airbnb {input_params.location}",
    ]
    try:
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise RuntimeError("Playwright is not installed. Run: pip install -r requirements.txt") from exc

    results: list[GoogleMapResult] = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=input_params.headless, args=["--no-sandbox"])
        context = await browser.new_context(user_agent=DEFAULT_USER_AGENT, locale="en-US")
        page = await context.new_page()
        page.set_default_timeout(input_params.timeout_ms)

        for query in queries:
            url = "https://www.google.com/search?" + urlencode({"q": query, "hl": "en"})
            try:
                await page.goto(url, wait_until="domcontentloaded")
                await asyncio.sleep(1.2)
            except Exception:
                LOGGER.warning("Google search query failed for %s", query)
                continue

            blocks = page.locator("a h3")
            count = min(await blocks.count(), 8)
            for index in range(count):
                heading = blocks.nth(index)
                name = normalize_text(await heading.inner_text())
                if not name:
                    continue
                parent_link = heading.locator("xpath=ancestor::a[1]")
                href = await parent_link.get_attribute("href")
                results.append(
                    GoogleMapResult(
                        name=name,
                        rating=None,
                        review_count=None,
                        location=input_params.location,
                        url=href,
                    )
                )

        await context.close()
        await browser.close()

    return results


def fetch_google_trends_sync(location: str) -> GoogleTrendSignal:
    keywords = [f"{location} hotel", f"{location} airbnb", f"{location} accommodation"]
    try:
        from pytrends.request import TrendReq
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise RuntimeError("pytrends is not installed. Run: pip install -r requirements.txt") from exc

    pytrends = TrendReq(hl="en-US", tz=540)
    pytrends.build_payload(keywords, timeframe="today 3-m", geo="JP")
    frame = pytrends.interest_over_time()
    if frame.empty:
        return GoogleTrendSignal(trend_score=0, trend_direction="stable", keywords=keywords)

    keyword_means = [int(frame[keyword].mean()) for keyword in keywords if keyword in frame]
    trend_score = round(sum(keyword_means) / max(1, len(keyword_means)))
    recent = frame[keywords[0]].tail(3).mean()
    prior = frame[keywords[0]].head(max(3, len(frame) - 3)).tail(3).mean()

    if recent > prior * 1.05:
        trend_direction = "up"
    elif recent < prior * 0.95:
        trend_direction = "down"
    else:
        trend_direction = "stable"

    return GoogleTrendSignal(trend_score=trend_score, trend_direction=trend_direction, keywords=keywords)


async def fetch_google_trends_signal(location: str) -> GoogleTrendSignal:
    try:
        return await asyncio.to_thread(fetch_google_trends_sync, location)
    except Exception as exc:  # pragma: no cover
        LOGGER.exception("Google Trends fetch failed. Falling back to stable signal. Error: %s", exc)
        return GoogleTrendSignal(
            trend_score=0,
            trend_direction="stable",
            keywords=[f"{location} hotel", f"{location} airbnb", f"{location} accommodation"],
        )


async def fetch_beds24_summary(input_params: PricingInput) -> Beds24Summary | None:
    if not input_params.beds24_token:
        return None
    room_ids = input_params.beds24_room_ids
    scope_label: str | None = None
    if not room_ids and input_params.beds24_property_ids and len(input_params.beds24_property_ids) == 1:
        room_ids = select_room_ids_for_guests(input_params.beds24_property_ids[0], input_params.guests) or None
        if room_ids:
            scope_label = f"{input_params.guests}-guest room group"
    elif room_ids:
        scope_label = "selected room set"
    else:
        scope_label = "whole property"
    client = Beds24Client(
        token=input_params.beds24_token,
        base_url=input_params.beds24_base_url,
        min_interval_seconds=5.0,
    )
    try:
        summary = await client.fetch_summary(
            checkin=input_params.checkin,
            checkout=input_params.checkout,
            property_ids=input_params.beds24_property_ids,
            room_ids=room_ids,
            scope_label=scope_label,
        )
        LOGGER.info(
            "Beds24 summary | scope=%s | total_units=%s | empty_units=%s | recent_bookings_7d=%s | confident=%s",
            summary.scope_label,
            summary.total_units,
            summary.empty_units,
            summary.recent_bookings_7d,
            summary.availability_confident,
        )
        return summary
    except Exception as exc:  # pragma: no cover
        LOGGER.exception("Beds24 integration failed. Continuing without PMS occupancy data. Error: %s", exc)
        return None


def enrich_ota_records_with_google_results(records: list[UnifiedListing], google_results: list[GoogleMapResult]) -> list[UnifiedListing]:
    enriched = list(records)
    existing_titles = {normalize_text(record.title).lower() for record in records}
    for index, result in enumerate(google_results, start=1):
        normalized_name = normalize_text(result.name).lower()
        if not normalized_name or normalized_name in existing_titles:
            continue
        enriched.append(
            UnifiedListing(
                source="google_maps",
                id=f"google-{index}-{normalized_name}",
                title=result.name,
                price=None,
                rating=result.rating,
                reviews=result.review_count,
                capacity=None,
                property_type=None,
                lat=result.lat,
                lng=result.lng,
                url=result.url,
                location=result.location,
            )
        )
    return enriched


def deduplicate_listings(records: list[UnifiedListing]) -> list[UnifiedListing]:
    deduped: list[UnifiedListing] = []
    for record in records:
        merged = False
        for existing in deduped:
            title_similarity = similarity(record.title, existing.title)
            distance = haversine_km(record.lat, record.lng, existing.lat, existing.lng)
            generic_title = "listing" in record.title.lower() and "listing" in existing.title.lower()
            same_url = bool(record.url and existing.url and record.url == existing.url)
            if same_url or ((title_similarity >= 0.88 and not generic_title) or (distance is not None and distance <= 0.15)):
                if existing.price is None and record.price is not None:
                    existing.price = record.price
                if existing.rating is None and record.rating is not None:
                    existing.rating = record.rating
                if existing.reviews is None and record.reviews is not None:
                    existing.reviews = record.reviews
                if existing.capacity is None and record.capacity is not None:
                    existing.capacity = record.capacity
                if existing.property_type is None and record.property_type is not None:
                    existing.property_type = record.property_type
                existing.metadata.setdefault("sources", set()).add(record.source)
                merged = True
                break
        if not merged:
            record.metadata["sources"] = {record.source}
            deduped.append(record)

    for record in deduped:
        sources = record.metadata.get("sources", set())
        if isinstance(sources, set):
            record.metadata["sources"] = sorted(sources)
    return deduped


def classify_ring(record: UnifiedListing, target: PricingInput) -> str | None:
    capacity = record.capacity
    price = record.price
    normalized_type = normalize_property_type(record.property_type)
    target_type = normalize_property_type(target.target_property_type)
    distance = record.distance_km

    if (
        normalized_type == target_type
        and capacity is not None
        and abs(capacity - target.guests) <= 1
        and (distance is None or distance <= 1.0)
    ):
        return "core"

    if (
        capacity is not None
        and abs(capacity - target.guests) <= 1
        and price is not None
        and target.base_price > 0
        and abs(price - target.base_price) / target.base_price <= 0.40
    ):
        return "functional"

    if capacity is not None and abs(capacity - target.guests) <= 2 and (distance is None or distance <= 3.0):
        return "market"

    return None


def apply_ring_classification(records: list[UnifiedListing], target: PricingInput, anchor_lat: float | None = None, anchor_lng: float | None = None) -> list[UnifiedListing]:
    classified: list[UnifiedListing] = []
    for record in records:
        record.distance_km = haversine_km(anchor_lat, anchor_lng, record.lat, record.lng) if anchor_lat is not None and anchor_lng is not None else None
        record.ring = classify_ring(record, target)
        record.similarity_score = similarity(record.title, target.location)
        classified.append(record)
    return classified


def median_price(records: list[UnifiedListing]) -> float | None:
    prices = [record.price for record in records if record.price is not None]
    if not prices:
        return None
    return round(statistics.median(prices), 2)


def min_price(records: list[UnifiedListing]) -> float | None:
    prices = [record.price for record in records if record.price is not None]
    return round(min(prices), 2) if prices else None


def max_price(records: list[UnifiedListing]) -> float | None:
    prices = [record.price for record in records if record.price is not None]
    return round(max(prices), 2) if prices else None


def compute_market_metrics(records: list[UnifiedListing]) -> MarketMetrics:
    core = [record for record in records if record.ring == "core"]
    functional = [record for record in records if record.ring == "functional"]
    market = [record for record in records if record.ring == "market"]
    priced_core = [record for record in core if record.price is not None]
    priced_functional = [record for record in functional if record.price is not None]
    priced_market = [record for record in market if record.price is not None]
    priced_total = [record for record in records if record.price is not None]

    ota_breakdown: dict[str, dict[str, float | int | None]] = {}
    grouped: dict[str, list[UnifiedListing]] = {}
    for record in records:
        grouped.setdefault(record.source, []).append(record)

    for source, source_records in grouped.items():
        prices = [record.price for record in source_records if record.price is not None]
        ota_breakdown[source] = {
            "avg_price": round(sum(prices) / len(prices), 2) if prices else None,
            "listing_count": len(source_records),
            "priced_listing_count": len(prices),
        }

    return MarketMetrics(
        core_count=len(core),
        functional_count=len(functional),
        market_count=len(market),
        priced_core_count=len(priced_core),
        priced_functional_count=len(priced_functional),
        priced_market_count=len(priced_market),
        priced_total_count=len(priced_total),
        core_median=median_price(core),
        functional_median=median_price(functional),
        market_floor=min_price(market or functional or core),
        market_ceiling=max_price(market or functional or core),
        ota_breakdown=ota_breakdown,
    )


def compute_pricing_decision(
    *,
    target: PricingInput,
    metrics: MarketMetrics,
    google_trend: GoogleTrendSignal,
) -> PricingDecision:
    days_to_checkin = (datetime.strptime(target.checkin, "%Y-%m-%d").date() - date.today()).days
    empty_ratio = target.empty_units / target.total_units if target.total_units > 0 else 0.0

    if target.recent_bookings_7d >= max(1, math.ceil(target.total_units * 0.3)):
        booking_velocity = "fast"
    elif target.recent_bookings_7d >= 1:
        booking_velocity = "steady"
    else:
        booking_velocity = "slow"

    if empty_ratio >= 0.5:
        vacancy_pressure = "high"
    elif empty_ratio >= 0.2:
        vacancy_pressure = "medium"
    else:
        vacancy_pressure = "low"

    if metrics.core_count >= 5 and metrics.core_median is not None:
        base = metrics.core_median
        confidence = "high"
        reason = "Using core ring median because at least 5 core comps were found."
    elif metrics.functional_count >= 5 and metrics.functional_median is not None:
        base = metrics.functional_median
        confidence = "medium"
        reason = "Falling back to functional ring median because core comp depth is limited."
    else:
        fallback_floor = metrics.market_floor or target.base_price
        base = fallback_floor + 1000
        confidence = "low"
        reason = "Falling back to market floor + 1000 because comparable depth is limited."

    if google_trend.trend_direction == "up":
        base *= 1.1
        reason += " Demand trend is up."
    elif google_trend.trend_direction == "down":
        base *= 0.9
        reason += " Demand trend is down."

    if vacancy_pressure == "high" and booking_velocity == "slow":
        base *= 0.88
        reason += " High vacancy pressure and slow recent bookings triggered a fill-rate discount."
    elif vacancy_pressure == "medium" and booking_velocity == "slow":
        base *= 0.94
        reason += " Medium vacancy pressure and slow bookings triggered a modest discount."
    elif vacancy_pressure == "low" and booking_velocity == "fast" and confidence != "low":
        base *= 1.05
        reason += " Low vacancy pressure and fast recent bookings support a modest premium."

    if days_to_checkin <= 2 and not target.booked:
        base = max(metrics.market_floor or 0, base - 2000)
        reason += " Last-minute vacancy adjustment applied."

    price_floor = int(max(0, round(base * 0.9)))
    price_ceiling = int(round(base * 1.1))
    suggested = int(round(base))
    return PricingDecision(
        suggested_price=suggested,
        confidence=confidence,
        price_range=[price_floor, price_ceiling],
        reason=reason,
        adjusted_base=round(base, 2),
        vacancy_pressure=vacancy_pressure,
        booking_velocity=booking_velocity,
    )


def build_line_report(
    *,
    target: PricingInput,
    metrics: MarketMetrics,
    trend: GoogleTrendSignal,
    decision: PricingDecision,
) -> str:
    trend_label = {"up": "Rising", "down": "Falling", "stable": "Stable"}.get(trend.trend_direction, "Stable")
    trend_icon = {"up": "📈", "down": "📉", "stable": "➡️"}.get(trend.trend_direction, "➡️")
    lines = [
        f"Market Snapshot ({target.guests} Guests)",
        f"Core comps: {metrics.core_count} ({decision.confidence})",
        f"Functional comps: {metrics.functional_count}",
        f"Market comps: {metrics.market_count}",
        f"Priced listings usable: {metrics.priced_total_count}",
        f"Vacancy pressure: {decision.vacancy_pressure}",
        f"Booking velocity: {decision.booking_velocity}",
    ]
    for source in ["airbnb", "booking", "agoda", "trip", "rakuten"]:
        breakdown = metrics.ota_breakdown.get(source)
        if breakdown and breakdown["avg_price"] is not None:
            lines.append(
                f"{source.title()} avg: ¥{int(breakdown['avg_price']):,} ({int(breakdown['priced_listing_count'] or 0)}/{int(breakdown['listing_count'] or 0)} priced)"
            )
    lines.extend(
        [
            f"Floor: {'n/a' if metrics.market_floor is None else f'¥{int(metrics.market_floor):,}'}",
            f"Ceiling: {'n/a' if metrics.market_ceiling is None else f'¥{int(metrics.market_ceiling):,}'}",
            f"Trend: {trend_label} {trend_icon}",
            f"Suggested: ¥{decision.price_range[0]:,} – ¥{decision.price_range[1]:,}",
            f"Confidence: {decision.confidence.title()}",
            "Reason:",
            decision.reason,
        ]
    )
    return "\n".join(lines)


def serialize_output(
    *,
    target: PricingInput,
    records: list[UnifiedListing],
    google_maps: list[GoogleMapResult],
    trend: GoogleTrendSignal,
    beds24_summary: Beds24Summary | None,
    metrics: MarketMetrics,
    decision: PricingDecision,
    report: str,
) -> dict[str, Any]:
    return {
        "input": asdict(target),
        "pricing": {
            "suggested_price": decision.suggested_price,
            "confidence": decision.confidence,
            "range": decision.price_range,
            "reason": decision.reason,
            "vacancy_pressure": decision.vacancy_pressure,
            "booking_velocity": decision.booking_velocity,
        },
        "market": {
            "core": metrics.core_count,
            "functional": metrics.functional_count,
            "market": metrics.market_count,
            "priced_core": metrics.priced_core_count,
            "priced_functional": metrics.priced_functional_count,
            "priced_market": metrics.priced_market_count,
            "priced_total": metrics.priced_total_count,
            "floor": metrics.market_floor,
            "ceiling": metrics.market_ceiling,
            "core_median": metrics.core_median,
            "functional_median": metrics.functional_median,
        },
        "ota_breakdown": {
            f"{source}_avg": values.get("avg_price")
            for source, values in metrics.ota_breakdown.items()
        } | {
            f"{source}_count": values.get("listing_count")
            for source, values in metrics.ota_breakdown.items()
        } | {
            f"{source}_priced_count": values.get("priced_listing_count")
            for source, values in metrics.ota_breakdown.items()
        },
        "google_signals": {
            "trend": trend.trend_direction,
            "score": trend.trend_score,
            "keywords": trend.keywords,
            "maps_results": [asdict(item) for item in google_maps],
        },
        "beds24": serialize_beds24_summary(beds24_summary),
        "listings": [asdict(item) for item in records],
        "line_report": report,
    }


def save_outputs(output_dir: str, payload: dict[str, Any]) -> tuple[Path, Path]:
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    json_path = destination / "market_fusion_report.json"
    line_path = destination / "market_fusion_line_report.txt"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    line_path.write_text(payload["line_report"], encoding="utf-8")
    return json_path, line_path


async def run_engine(input_params: PricingInput) -> dict[str, Any]:
    beds24_summary = await fetch_beds24_summary(input_params)
    if beds24_summary is not None:
        input_params.total_units = beds24_summary.total_units or input_params.total_units
        if beds24_summary.empty_units is not None:
            input_params.empty_units = beds24_summary.empty_units
        input_params.recent_bookings_7d = beds24_summary.recent_bookings_7d

    collector_tasks = await asyncio.gather(
        safe_collect("airbnb", lambda: fetch_airbnb(input_params)),
        safe_collect("booking", lambda: fetch_booking(input_params)),
        safe_collect("agoda", lambda: fetch_agoda(input_params)),
        safe_collect("trip", lambda: fetch_trip(input_params)),
        safe_collect("rakuten", lambda: fetch_rakuten(input_params)),
        safe_collect("google_maps", lambda: fetch_google_maps_discovery(input_params)),
        return_exceptions=False,
    )
    airbnb, booking, agoda, trip, rakuten, google_maps_raw = collector_tasks
    google_maps: list[GoogleMapResult] = list(google_maps_raw)
    trend = await fetch_google_trends_signal(input_params.location)

    merged = deduplicate_listings(airbnb + booking + agoda + trip + rakuten)
    merged = enrich_ota_records_with_google_results(merged, google_maps)
    merged = await enrich_listing_details(merged, input_params)
    anchor_lat, anchor_lng, merged = await geocode_records(merged, input_params)
    classified = apply_ring_classification(merged, input_params, anchor_lat=anchor_lat, anchor_lng=anchor_lng)
    metrics = compute_market_metrics(classified)
    decision = compute_pricing_decision(target=input_params, metrics=metrics, google_trend=trend)
    report = build_line_report(target=input_params, metrics=metrics, trend=trend, decision=decision)
    payload = serialize_output(
        target=input_params,
        records=classified,
        google_maps=google_maps,
        trend=trend,
        beds24_summary=beds24_summary,
        metrics=metrics,
        decision=decision,
        report=report,
    )
    json_path, line_path = save_outputs(input_params.output_dir, payload)
    LOGGER.info("Market fusion report saved to %s", json_path.resolve())
    LOGGER.info("LINE report saved to %s", line_path.resolve())
    return payload


async def main() -> None:
    args = parse_args()
    configure_logging(args.verbose)
    input_params = PricingInput(
        location=args.location,
        checkin=args.checkin,
        checkout=args.checkout,
        guests=args.guests,
        target_property_type=args.target_property_type,
        base_price=args.base_price,
        max_pages=args.max_pages,
        booked=args.booked,
        headless=args.headless,
        timeout_ms=args.timeout_ms,
        output_dir=args.output_dir,
        detail_enrichment_limit=args.detail_enrichment_limit,
        geocode_limit=args.geocode_limit,
        total_units=args.total_units,
        empty_units=args.empty_units,
        recent_bookings_7d=args.recent_bookings_7d,
        beds24_token=args.beds24_token,
        beds24_property_ids=[item.strip() for item in args.beds24_properties.split(",") if item.strip()] or None,
        beds24_base_url=args.beds24_base_url,
    )
    payload = await run_engine(input_params)
    print(json.dumps(payload["pricing"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
