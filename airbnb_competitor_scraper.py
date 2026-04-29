"""
Airbnb competitor discovery and pricing summary pipeline for a multi-room host.

This script:
1. Searches Airbnb for one or more guest counts with Playwright
2. Captures Airbnb payloads when possible and falls back to rendered HTML
3. Excludes the user's own listings
4. Ranks similar competitor listings by room-size fit
5. Builds market pricing summaries
6. Optionally pushes a pricing digest to LINE Messaging API
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import random
import re
import statistics
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote_plus, urlencode


LOGGER = logging.getLogger("airbnb_scraper")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
PAGE_SIZE = 20
DEFAULT_LOCATION = "Sakuragawa, Naniwa-ku, Osaka, Japan"
DEFAULT_GUEST_GROUPS = (5, 6, 8, 10)


@dataclass
class ListingRecord:
    listing_id: str
    title: str | None
    url: str | None
    price_per_night: float | None
    total_price: float | None
    rating: float | None
    number_of_reviews: int | None
    property_type: str | None
    guest_capacity: int | None
    location: str | None
    superhost_status: bool | None
    competitor_match_band: str | None = None
    competitor_match_score: float | None = None
    competitor_match_reason: str | None = None
    is_own_listing: bool = False
    source: str = "Airbnb"
    search_guests: int | None = None


@dataclass(frozen=True)
class OwnListingProfile:
    room_label: str
    listing_id: str
    guest_capacity: int


@dataclass
class PricingRecommendation:
    guest_group: int
    capacity_band: str
    listing_count: int
    comparable_count: int
    priced_listing_count: int
    confidence_label: str
    confidence_score: float
    median_price: float | None
    average_price: float | None
    min_price: float | None
    max_price: float | None
    suggested_floor: float | None
    suggested_target: float | None
    suggested_ceiling: float | None
    action: str
    notes: str
    research_summary: list[str]
    top_competitors: list[dict[str, Any]]


DEFAULT_OWN_LISTINGS: tuple[OwnListingProfile, ...] = (
    OwnListingProfile(room_label="406", listing_id="832332289938791515", guest_capacity=6),
    OwnListingProfile(room_label="405", listing_id="786396165361706286", guest_capacity=6),
    OwnListingProfile(room_label="403", listing_id="839346933121225597", guest_capacity=5),
    OwnListingProfile(room_label="803", listing_id="839348188748003979", guest_capacity=6),
    OwnListingProfile(room_label="505", listing_id="801231414709637238", guest_capacity=6),
    OwnListingProfile(room_label="502", listing_id="832327728034521880", guest_capacity=6),
    OwnListingProfile(room_label="503", listing_id="801234490148197730", guest_capacity=6),
    OwnListingProfile(room_label="401", listing_id="839344737367532792", guest_capacity=8),
    OwnListingProfile(room_label="805", listing_id="839349091475687044", guest_capacity=8),
    OwnListingProfile(room_label="703", listing_id="801228951247147000", guest_capacity=10),
    OwnListingProfile(room_label="502 sub", listing_id="1484489884965702397", guest_capacity=6),
)


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover Airbnb competitor listings and build pricing summaries.",
    )
    parser.add_argument("--location", default=DEFAULT_LOCATION, help="Search location.")
    parser.add_argument("--checkin-date", required=True, help="Check-in date (YYYY-MM-DD).")
    parser.add_argument("--checkout-date", required=True, help="Check-out date (YYYY-MM-DD).")
    parser.add_argument("--guests", type=int, default=6, help="Single guest count to scan.")
    parser.add_argument(
        "--guest-groups",
        default="5,6,8,10",
        help="Comma-separated guest counts to scan in one run. Example: 5,6,8,10",
    )
    parser.add_argument("--max-pages", type=int, default=5, help="Maximum pages to scan per guest count.")
    parser.add_argument("--output-dir", default="outputs", help="Output directory.")
    parser.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run the browser in headless mode.",
    )
    parser.add_argument("--timeout-ms", type=int, default=45_000, help="Navigation timeout in milliseconds.")
    parser.add_argument("--proxy", default=None, help="Optional Playwright proxy server.")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    parser.add_argument(
        "--include-own-listings",
        action="store_true",
        help="Keep your known listing IDs in the output instead of excluding them.",
    )
    parser.add_argument(
        "--line-push",
        action="store_true",
        help="Push the pricing summary to LINE Messaging API using env vars.",
    )
    parser.add_argument(
        "--line-channel-access-token",
        default=None,
        help="LINE channel access token. Falls back to LINE_CHANNEL_ACCESS_TOKEN env var.",
    )
    parser.add_argument(
        "--line-user-id",
        default=None,
        help="LINE recipient user ID. Falls back to LINE_USER_ID env var.",
    )
    parser.add_argument(
        "--line-max-items",
        type=int,
        default=3,
        help="How many competitors to show per guest group in the LINE digest.",
    )
    return parser.parse_args()


def validate_date(value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid date '{value}'. Expected YYYY-MM-DD.") from exc
    return value


def parse_guest_groups(value: str, fallback_guest: int) -> list[int]:
    if not value.strip():
        return [fallback_guest]
    groups = sorted({int(part.strip()) for part in value.split(",") if part.strip()})
    if not groups:
        return [fallback_guest]
    return groups


def build_search_url(
    *,
    location: str,
    checkin_date: str,
    checkout_date: str,
    guests: int,
    items_offset: int = 0,
) -> str:
    slug = quote_plus(location)
    query = urlencode(
        {
            "check_in": checkin_date,
            "check_out": checkout_date,
            "adults": guests,
            "items_offset": items_offset,
            "section_offset": 3,
            "search_type": "FILTER_CHANGE",
            "source_impression_id": "p3_automation_dynamic_pricing",
            "channel": "EXPLORE",
        }
    )
    return f"https://www.airbnb.com/s/{slug}/homes?{query}"


def load_own_listing_profiles() -> dict[str, OwnListingProfile]:
    return {profile.listing_id: profile for profile in DEFAULT_OWN_LISTINGS}


def capacity_band(capacity: int | None) -> str | None:
    if capacity is None:
        return None
    if capacity <= 6:
        return "5-6 guests"
    if capacity <= 8:
        return "7-8 guests"
    return "9-10 guests"


def random_delay_seconds() -> float:
    return random.uniform(3, 7)


def extract_first_number(text: str | None) -> float | None:
    if not text:
        return None
    match = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)", text.replace("\xa0", " "))
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


def extract_int(text: str | None) -> int | None:
    number = extract_first_number(text)
    return int(number) if number is not None else None


def clean_text(value: str | None) -> str | None:
    if not value:
        return None
    normalized = re.sub(r"\s+", " ", value).strip()
    return normalized or None


def infer_property_type(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(
        r"\b(entire (?:rental )?(?:unit|apartment|home|place)|apartment|home|hotel room|private room|shared room)\b",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    return match.group(1)


def infer_guest_capacity(text: str | None) -> int | None:
    if not text:
        return None
    patterns = [
        r"([0-9]+)\s+guests?",
        r"maximum\s+([0-9]+)\s+people",
        r"([0-9]+)\s+people\s+can\s+stay",
        r"sleeps?\s+([0-9]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def infer_location(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(r"\b(?:Apartment|Home|Room|Hotel room)\s+in\s+([^|]+)", text, flags=re.IGNORECASE)
    if match:
        return clean_text(match.group(1))
    return None


def infer_price_from_text(text: str | None, nights: int | None = None) -> tuple[float | None, float | None]:
    if not text:
        return None, None

    total_price = None
    price_per_night = None
    lowered = text.lower()

    total_patterns = [
        r"([¥$€£]\s*[0-9][0-9,]*)\s*(?:total|for\s+[0-9]+\s+nights?)",
        r"show price breakdown[^¥$€£]*([¥$€£]\s*[0-9][0-9,]*)",
    ]
    for pattern in total_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            total_price = extract_currency_amount(match.group(1))
            if total_price is not None:
                break

    nightly_patterns = [
        r"([¥$€£]\s*[0-9][0-9,]*)\s*(?:/|per)\s*night",
        r"nightly[^¥$€£]*([¥$€£]\s*[0-9][0-9,]*)",
    ]
    for pattern in nightly_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            price_per_night = extract_currency_amount(match.group(1))
            if price_per_night is not None:
                break

    if total_price is None:
        currencies = re.findall(r"[¥$€£]\s*[0-9][0-9,]*", text)
        if len(currencies) == 1 and ("price breakdown" in lowered or "nights" in lowered):
            total_price = extract_currency_amount(currencies[0])

    if price_per_night is None and total_price is not None:
        inferred_nights = nights
        if inferred_nights is None:
            match = re.search(r"([0-9]+)\s+nights?", text, flags=re.IGNORECASE)
            if match:
                inferred_nights = int(match.group(1))
        if inferred_nights and inferred_nights > 0:
            price_per_night = round(total_price / inferred_nights, 2)

    return price_per_night, total_price


def normalize_url(url: str | None) -> str | None:
    if not url:
        return None
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return f"https://www.airbnb.com{url}"


def deep_get(container: Any, path: Iterable[Any], default: Any = None) -> Any:
    current = container
    for key in path:
        if isinstance(current, dict):
            current = current.get(key)
        elif isinstance(current, list) and isinstance(key, int):
            if key >= len(current):
                return default
            current = current[key]
        else:
            return default
        if current is None:
            return default
    return current


def walk_json(obj: Any) -> Iterable[Any]:
    stack = [obj]
    while stack:
        current = stack.pop()
        yield current
        if isinstance(current, dict):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def extract_candidate_results(payload: Any) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for node in walk_json(payload):
        if not isinstance(node, dict):
            continue
        if "listing" in node and isinstance(node["listing"], dict):
            candidates.append(node)
            continue
        if "listingId" in node or "listing_id" in node:
            candidates.append(node)
    return candidates


def extract_currency_amount(text: str | None, keywords: tuple[str, ...] = ()) -> float | None:
    if not text:
        return None
    haystack = text.lower()
    if keywords and not any(keyword in haystack for keyword in keywords):
        return None
    match = re.search(r"(?:[$¥€£]\s*)?([0-9][0-9,]*)", text)
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


def parse_price_fields(pricing: dict[str, Any] | None) -> tuple[float | None, float | None]:
    if not pricing:
        return None, None

    values_to_try = [
        deep_get(pricing, ["structuredStayDisplayPrice", "primaryLine", "price"]),
        deep_get(pricing, ["structuredStayDisplayPrice", "secondaryLine", "price"]),
        pricing.get("price"),
        pricing.get("primaryLine"),
        pricing.get("secondaryLine"),
    ]
    price_per_night = extract_currency_amount(next((v for v in values_to_try[:1] if v), None))
    total_price = extract_currency_amount(next((v for v in values_to_try[1:] if v), None))

    if price_per_night is None:
        for node in walk_json(pricing):
            if isinstance(node, str):
                candidate = extract_currency_amount(node, ("night", "/"))
                if candidate is not None and "night" in node.lower():
                    price_per_night = candidate
                    break

    if total_price is None:
        for node in walk_json(pricing):
            if isinstance(node, str):
                candidate = extract_currency_amount(node, ("total",))
                if candidate is not None:
                    total_price = candidate
                    break

    return price_per_night, total_price


def parse_listing_data(result: dict[str, Any], search_guests: int | None = None) -> ListingRecord | None:
    listing = result.get("listing", result)
    if not isinstance(listing, dict):
        return None

    listing_id = (
        listing.get("id")
        or listing.get("listingId")
        or result.get("listingId")
        or result.get("listing_id")
    )
    if not listing_id:
        return None

    pricing = result.get("pricingQuote") or result.get("pricing") or result.get("price")
    price_per_night, total_price = parse_price_fields(pricing if isinstance(pricing, dict) else None)

    badges = result.get("badges") or listing.get("badges") or []
    superhost = None
    for badge in badges:
        badge_text = None
        if isinstance(badge, dict):
            badge_text = badge.get("text") or badge.get("label")
        elif isinstance(badge, str):
            badge_text = badge
        if badge_text and "superhost" in badge_text.lower():
            superhost = True
            break
    if superhost is None and listing.get("isSuperhost") is not None:
        superhost = bool(listing.get("isSuperhost"))

    rating_text = listing.get("avgRatingLocalized") or listing.get("starRating") or result.get("avgRatingLocalized")
    reviews_text = (
        listing.get("formattedBadges")
        or listing.get("reviewsCount")
        or result.get("reviewsCount")
        or listing.get("reviewCount")
    )

    capacity = (
        extract_int(listing.get("personCapacity"))
        if isinstance(listing.get("personCapacity"), str)
        else listing.get("personCapacity")
    )
    if capacity is None:
        structured_content = listing.get("structuredContent") or {}
        for node in walk_json(structured_content):
            if isinstance(node, str) and "guest" in node.lower():
                capacity = extract_int(node)
                if capacity is not None:
                    break
    if capacity is None:
        for node in walk_json(result):
            if isinstance(node, str) and "guest" in node.lower():
                capacity = extract_int(node)
                if capacity is not None:
                    break

    location = (
        listing.get("localizedCity")
        or listing.get("city")
        or deep_get(listing, ["contextualPictures", 0, "caption"])
        or result.get("location")
    )

    property_type = (
        listing.get("roomAndPropertyType")
        or listing.get("roomTypeCategory")
        or listing.get("propertyType")
    )
    title = listing.get("name") or listing.get("title") or result.get("name")
    url = normalize_url(listing.get("url") or result.get("url") or f"/rooms/{listing_id}")

    if property_type is None:
        property_type = infer_property_type(title)
    if capacity is None:
        capacity = infer_guest_capacity(title)
    if location is None:
        location = infer_location(title)

    if price_per_night is None and total_price is None:
        fallback_price, fallback_total = infer_price_from_text(title)
        price_per_night = fallback_price
        total_price = fallback_total

    rating = None
    if isinstance(rating_text, (int, float)):
        rating = float(rating_text)
    elif isinstance(rating_text, str):
        rating = extract_first_number(rating_text)

    reviews = None
    if isinstance(reviews_text, int):
        reviews = reviews_text
    elif isinstance(reviews_text, str):
        reviews = extract_int(reviews_text)
    elif isinstance(reviews_text, list):
        for value in reviews_text:
            if isinstance(value, dict):
                candidate = value.get("text") or value.get("label")
                reviews = extract_int(candidate)
                if reviews is not None:
                    break

    return ListingRecord(
        listing_id=str(listing_id),
        title=title,
        url=url,
        price_per_night=price_per_night,
        total_price=total_price,
        rating=rating,
        number_of_reviews=reviews,
        property_type=property_type,
        guest_capacity=int(capacity) if capacity is not None else None,
        location=location,
        superhost_status=superhost,
        search_guests=search_guests,
    )


def is_entire_place(property_type: str | None) -> bool:
    if not property_type:
        return False
    normalized = property_type.lower()
    return "entire" in normalized or "apartment" in normalized or "unit" in normalized


def nightly_price(record: ListingRecord, nights: int) -> float | None:
    if record.price_per_night is not None:
        return record.price_per_night
    if record.total_price is not None and nights > 0:
        return round(record.total_price / nights, 2)
    return None


def match_score(candidate: ListingRecord, target_capacity: int) -> tuple[float | None, str]:
    if candidate.guest_capacity is None:
        return None, "capacity unavailable"

    gap = abs(candidate.guest_capacity - target_capacity)
    if gap == 0:
        score = 1.0
        reason = "exact capacity match"
    elif gap == 1:
        score = 0.85
        reason = "within 1 guest"
    elif gap == 2:
        score = 0.65
        reason = "within 2 guests"
    elif gap == 3:
        score = 0.4
        reason = "within 3 guests"
    else:
        score = 0.2
        reason = "broad market comparison only"

    if is_entire_place(candidate.property_type):
        score = min(score + 0.05, 1.0)
        reason = f"{reason}, entire place"
    return score, reason


def enrich_competitor_metadata(records: list[ListingRecord], own_profiles: dict[str, OwnListingProfile]) -> list[ListingRecord]:
    enriched: list[ListingRecord] = []
    for record in records:
        if record.listing_id in own_profiles:
            profile = own_profiles[record.listing_id]
            record.is_own_listing = True
            record.competitor_match_band = capacity_band(profile.guest_capacity)
            record.competitor_match_score = 1.0
            record.competitor_match_reason = f"your own listing: room {profile.room_label}"
        else:
            target_capacity = record.search_guests or record.guest_capacity or 0
            record.competitor_match_band = capacity_band(record.guest_capacity or target_capacity)
            record.competitor_match_score, record.competitor_match_reason = match_score(record, target_capacity)
        enriched.append(record)
    return enriched


async def human_pause(min_seconds: float = 0.5, max_seconds: float = 1.6) -> None:
    await asyncio.sleep(random.uniform(min_seconds, max_seconds))


async def simulate_human_scroll(page: Any, iterations: int = 5) -> None:
    for _ in range(iterations):
        step = random.randint(500, 1400)
        await page.mouse.wheel(0, step)
        await human_pause(0.7, 1.5)


async def dismiss_popups(page: Any) -> None:
    selectors = [
        '[data-testid="accept-btn"]',
        '[data-testid="close-button"]',
        'button[aria-label="Close"]',
        'button[aria-label="Dismiss"]',
    ]
    for selector in selectors:
        locator = page.locator(selector)
        try:
            if await locator.count():
                await locator.first.click(timeout=1500)
                await human_pause(0.2, 0.5)
        except Exception:
            continue


async def collect_html_cards(page: Any, search_guests: int) -> list[ListingRecord]:
    anchors = page.locator('a[href*="/rooms/"]')
    records_by_id: dict[str, ListingRecord] = {}
    count = min(await anchors.count(), 250)

    for index in range(count):
        anchor = anchors.nth(index)
        href = await anchor.get_attribute("href")
        if not href or "/rooms/" not in href:
            continue
        match = re.search(r"/rooms/(\d+)", href)
        if not match:
            continue
        listing_id = match.group(1)
        if listing_id in records_by_id:
            continue

        anchor_text = clean_text(await anchor.inner_text())
        aria_label = clean_text(await anchor.get_attribute("aria-label"))

        card_text = None
        for xpath in (
            "xpath=ancestor::*[@itemprop='itemListElement'][1]",
            "xpath=ancestor::div[@data-testid='card-container'][1]",
            "xpath=ancestor::div[3]",
        ):
            try:
                card_text = clean_text(await anchor.locator(xpath).inner_text())
            except Exception:
                card_text = None
            if card_text:
                break

        combined_text = " | ".join(part for part in [aria_label, anchor_text, card_text] if part)
        title = aria_label or anchor_text
        if not title and card_text:
            title = card_text.split("|")[0][:180].strip()

        rating = None
        reviews = None
        price_per_night = None
        total_price = None
        guest_capacity = None
        property_type = None
        superhost = None

        if combined_text:
            rating_match = re.search(r"(\d\.\d)\s*(?:out of 5|stars?)", combined_text, flags=re.IGNORECASE)
            if not rating_match:
                rating_match = re.search(r"\b(\d\.\d)\b", combined_text)
            if rating_match:
                rating = float(rating_match.group(1))

            reviews_match = re.search(r"([0-9][0-9,]*)\s+reviews?", combined_text, flags=re.IGNORECASE)
            if reviews_match:
                reviews = int(reviews_match.group(1).replace(",", ""))

            guest_capacity = infer_guest_capacity(combined_text)
            property_type = infer_property_type(combined_text)
            inferred_price_per_night, inferred_total_price = infer_price_from_text(combined_text)
            price_per_night = inferred_price_per_night
            total_price = inferred_total_price

            if "superhost" in combined_text.lower():
                superhost = True

        if property_type is None:
            property_type = infer_property_type(title)
        if guest_capacity is None:
            guest_capacity = infer_guest_capacity(title)

        if price_per_night is None and total_price is None:
            price_per_night, total_price = infer_price_from_text(title)

        records_by_id[listing_id] = ListingRecord(
            listing_id=listing_id,
            title=title,
            url=normalize_url(href),
            price_per_night=price_per_night,
            total_price=total_price,
            rating=rating,
            number_of_reviews=reviews,
            property_type=property_type,
            guest_capacity=guest_capacity,
            location=infer_location(combined_text or title),
            superhost_status=superhost,
            search_guests=search_guests,
        )

    return list(records_by_id.values())


async def wait_for_search_content(page: Any, timeout_error: type[Exception]) -> bool:
    candidate_locators = [
        'a[href*="/rooms/"]',
        '[data-testid="card-container"]',
        '[itemprop="itemListElement"]',
    ]
    for selector in candidate_locators:
        try:
            await page.locator(selector).first.wait_for(state="visible", timeout=12_000)
            return True
        except timeout_error:
            continue
    return False


async def log_page_diagnostics(page: Any) -> None:
    try:
        current_url = page.url
    except Exception:
        current_url = "<unavailable>"

    try:
        title = await page.title()
    except Exception:
        title = "<unavailable>"

    try:
        room_links = await page.locator('a[href*="/rooms/"]').count()
    except Exception:
        room_links = -1

    LOGGER.debug("Page diagnostics | url=%s | title=%s | room_links=%s", current_url, title, room_links)


async def create_context(playwright: Any, headless: bool, proxy: str | None) -> tuple[Any, Any]:
    launch_kwargs: dict[str, Any] = {
        "headless": headless,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
        ],
    }
    if proxy:
        launch_kwargs["proxy"] = {"server": proxy}

    browser = await playwright.chromium.launch(**launch_kwargs)
    context = await browser.new_context(
        user_agent=DEFAULT_USER_AGENT,
        locale="en-US",
        timezone_id="Asia/Tokyo",
        viewport={"width": 1440, "height": 2200},
        java_script_enabled=True,
    )
    await context.add_init_script(
        """
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        window.chrome = { runtime: {} };
        Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        """
    )
    return browser, context


async def scrape_search_results(
    *,
    location: str,
    checkin_date: str,
    checkout_date: str,
    guests: int,
    max_pages: int,
    headless: bool,
    timeout_ms: int,
    proxy: str | None,
    own_profiles: dict[str, OwnListingProfile],
    include_own_listings: bool,
) -> list[ListingRecord]:
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError("Playwright is not installed. Run: pip install -r requirements.txt") from exc

    listings_by_id: dict[str, ListingRecord] = {}

    async with async_playwright() as playwright:
        browser, context = await create_context(playwright, headless=headless, proxy=proxy)
        page = await context.new_page()
        page.set_default_timeout(timeout_ms)
        captured_payloads: list[dict[str, Any]] = []

        async def capture_response(response: Any) -> None:
            url = response.url
            if "StaysSearch" not in url and "stays" not in url.lower():
                return
            content_type = response.headers.get("content-type", "")
            if "json" not in content_type.lower():
                return
            try:
                payload = await response.json()
            except Exception as exc:
                LOGGER.debug("Skipping non-JSON response %s: %s", url, exc)
                return
            captured_payloads.append({"url": url, "payload": payload})
            LOGGER.debug("Captured Airbnb search payload: %s", url)

        page.on("response", capture_response)

        for page_number in range(max_pages):
            items_offset = page_number * PAGE_SIZE
            target_url = build_search_url(
                location=location,
                checkin_date=checkin_date,
                checkout_date=checkout_date,
                guests=guests,
                items_offset=items_offset,
            )
            LOGGER.info("Scanning page %s/%s | guests=%s | offset=%s", page_number + 1, max_pages, guests, items_offset)
            try:
                await page.goto(target_url, wait_until="domcontentloaded")
                await human_pause(1.2, 2.4)
                await dismiss_popups(page)
                content_visible = await wait_for_search_content(page, PlaywrightTimeoutError)
                await simulate_human_scroll(page, iterations=6)
                await human_pause(1.5, 3.0)
                await log_page_diagnostics(page)
                if not content_visible:
                    LOGGER.debug("No visible search card selector matched before scrolling.")
            except PlaywrightTimeoutError:
                LOGGER.warning("Timeout while loading %s. Continuing with partial data.", target_url)
                await log_page_diagnostics(page)

            page_payloads = captured_payloads[:]
            captured_payloads.clear()

            parsed_any = False
            for item in page_payloads:
                for candidate in extract_candidate_results(item["payload"]):
                    record = parse_listing_data(candidate, search_guests=guests)
                    if not record:
                        continue
                    listings_by_id[record.listing_id] = record
                    parsed_any = True

            if not parsed_any:
                LOGGER.warning("API payload parsing yielded no listings for offset %s. Falling back to HTML.", items_offset)
                fallback_records = await collect_html_cards(page, search_guests=guests)
                LOGGER.debug("HTML fallback found %s room links.", len(fallback_records))
                for record in fallback_records:
                    listings_by_id.setdefault(record.listing_id, record)

            await asyncio.sleep(random_delay_seconds())

        await context.close()
        await browser.close()

    records = enrich_competitor_metadata(list(listings_by_id.values()), own_profiles)
    if not include_own_listings:
        records = [record for record in records if not record.is_own_listing]
    return records


def rank_competitors(records: list[ListingRecord], target_capacity: int, nights: int) -> list[ListingRecord]:
    ranked: list[tuple[tuple[float, float, float], ListingRecord]] = []
    for record in records:
        score, reason = match_score(record, target_capacity)
        record.competitor_match_score = score
        record.competitor_match_reason = reason
        record.competitor_match_band = capacity_band(record.guest_capacity or target_capacity)

        if score is None:
            continue
        price = nightly_price(record, nights)
        if price is None:
            continue
        if record.property_type and not is_entire_place(record.property_type):
            continue

        ranked.append(((-score, price, -(record.rating or 0.0)), record))

    ranked.sort(key=lambda item: item[0])
    return [record for _, record in ranked]


def build_pricing_recommendation(
    records: list[ListingRecord],
    *,
    target_capacity: int,
    nights: int,
    top_n: int = 5,
) -> PricingRecommendation:
    ranked = rank_competitors(records, target_capacity=target_capacity, nights=nights)
    comparable = [record for record in ranked if (record.competitor_match_score or 0) >= 0.65]
    priced_records = comparable or ranked

    all_priced_records = [record for record in records if nightly_price(record, nights) is not None]
    nightly_prices = [nightly_price(record, nights) for record in priced_records]
    nightly_prices = [price for price in nightly_prices if price is not None]
    priced_listing_count = len(all_priced_records)
    priced_coverage = priced_listing_count / len(records) if records else 0.0
    comparable_count = len(priced_records)

    confidence_score = min(
        1.0,
        (comparable_count / 8.0) * 0.7 + priced_coverage * 0.3,
    )
    if comparable_count >= 8 and priced_coverage >= 0.5:
        confidence_label = "high"
    elif comparable_count >= 4 and priced_coverage >= 0.25:
        confidence_label = "medium"
    else:
        confidence_label = "low"

    research_summary = [
        f"{len(records)} listings discovered",
        f"{priced_listing_count} listings with price data",
        f"{comparable_count} priced comparable listings used",
    ]

    if not nightly_prices:
        return PricingRecommendation(
            guest_group=target_capacity,
            capacity_band=capacity_band(target_capacity) or "unknown",
            listing_count=len(records),
            comparable_count=comparable_count,
            priced_listing_count=priced_listing_count,
            confidence_label="low",
            confidence_score=0.0,
            median_price=None,
            average_price=None,
            min_price=None,
            max_price=None,
            suggested_floor=None,
            suggested_target=None,
            suggested_ceiling=None,
            action="gather more data",
            notes="No priced comparable listings were found, so this report is not strong enough for pricing changes.",
            research_summary=research_summary,
            top_competitors=[],
        )

    median_price = round(statistics.median(nightly_prices), 2)
    average_price = round(statistics.mean(nightly_prices), 2)
    min_price = round(min(nightly_prices), 2)
    max_price = round(max(nightly_prices), 2)
    suggested_floor = round(median_price * 0.93, 2)
    suggested_target = round(median_price * 0.99, 2)
    suggested_ceiling = round(median_price * 1.08, 2)

    spread_ratio = (max_price - min_price) / median_price if median_price else 0
    if comparable_count < 3:
        action = "treat as low confidence"
        notes = "Too few priced competitors were found. Use this as directional research only, not as a final pricing decision."
    elif spread_ratio > 0.45:
        action = "optimize aggressively"
        notes = "Wide price spread in market. Review your listing quality and occupancy goals daily."
    elif median_price <= average_price * 0.95:
        action = "stay competitive"
        notes = "Market looks price-sensitive. Keep rates close to median unless demand is strong."
    else:
        action = "hold or test premium"
        notes = "Comparable listings support a modest premium if reviews and conversion are strong."

    top_competitors = []
    for record in ranked[:top_n]:
        top_competitors.append(
            {
                "listing_id": record.listing_id,
                "title": record.title,
                "url": record.url,
                "price_per_night": nightly_price(record, nights),
                "rating": record.rating,
                "reviews": record.number_of_reviews,
                "capacity": record.guest_capacity,
                "property_type": record.property_type,
                "match_score": record.competitor_match_score,
            }
        )

    return PricingRecommendation(
        guest_group=target_capacity,
        capacity_band=capacity_band(target_capacity) or "unknown",
        listing_count=len(records),
        comparable_count=comparable_count,
        priced_listing_count=priced_listing_count,
        confidence_label=confidence_label,
        confidence_score=round(confidence_score, 2),
        median_price=median_price,
        average_price=average_price,
        min_price=min_price,
        max_price=max_price,
        suggested_floor=suggested_floor,
        suggested_target=suggested_target,
        suggested_ceiling=suggested_ceiling,
        action=action,
        notes=notes,
        research_summary=research_summary,
        top_competitors=top_competitors,
    )


def format_currency(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"JPY {value:,.0f}"


def build_line_message(
    *,
    location: str,
    checkin_date: str,
    checkout_date: str,
    recommendations: list[PricingRecommendation],
    top_items: int,
) -> str:
    lines = [
        "Airbnb pricing digest",
        f"{location}",
        f"{checkin_date} to {checkout_date}",
        "",
    ]

    for recommendation in recommendations:
        lines.extend(
            [
                f"{recommendation.guest_group} guests | {recommendation.capacity_band}",
                f"Listings: {recommendation.listing_count} | Priced comps: {recommendation.comparable_count}",
                f"Confidence: {recommendation.confidence_label.title()} ({recommendation.confidence_score:.2f})",
                f"Median: {format_currency(recommendation.median_price)} | Range: {format_currency(recommendation.min_price)} - {format_currency(recommendation.max_price)}",
                f"Suggested: {format_currency(recommendation.suggested_floor)} to {format_currency(recommendation.suggested_ceiling)}",
                f"Action: {recommendation.action}",
                recommendation.notes,
            ]
        )
        for fact in recommendation.research_summary:
            lines.append(f"- {fact}")
        if recommendation.top_competitors:
            lines.append("Closest competitors:")
            for competitor in recommendation.top_competitors[:top_items]:
                title = competitor.get("title") or competitor["listing_id"]
                lines.append(
                    f"- {title[:40]} | {competitor.get('capacity') or '?'}p | {format_currency(competitor.get('price_per_night'))}"
                )
        lines.append("")

    return "\n".join(lines).strip()


def send_line_push_message(channel_access_token: str, user_id: str, text: str) -> None:
    payload = {
        "to": user_id,
        "messages": [
            {
                "type": "text",
                "text": text[:5000],
            }
        ],
    }
    request = urllib.request.Request(
        "https://api.line.me/v2/bot/message/push",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {channel_access_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            LOGGER.info("LINE push sent successfully with status %s.", response.status)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"LINE push failed with status {exc.code}: {body}") from exc


def save_results(records: list[ListingRecord], output_dir: str) -> tuple[Path, Path]:
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)

    json_path = destination / "airbnb_listings.json"
    csv_path = destination / "airbnb_listings.csv"
    payload = [asdict(record) for record in records]

    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    fieldnames = list(ListingRecord.__dataclass_fields__.keys())
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(payload)

    return json_path, csv_path


def save_pricing_outputs(
    recommendations: list[PricingRecommendation],
    line_message: str,
    output_dir: str,
) -> tuple[Path, Path]:
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)

    summary_path = destination / "pricing_summary.json"
    line_message_path = destination / "line_message.txt"

    summary_path.write_text(
        json.dumps([asdict(item) for item in recommendations], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    line_message_path.write_text(line_message, encoding="utf-8")
    return summary_path, line_message_path


async def run_pipeline(args: argparse.Namespace) -> dict[str, Any]:
    own_profiles = load_own_listing_profiles()
    checkin_date = validate_date(args.checkin_date)
    checkout_date = validate_date(args.checkout_date)
    if checkout_date <= checkin_date:
        raise ValueError("checkout-date must be later than checkin-date.")

    nights = (datetime.strptime(checkout_date, "%Y-%m-%d") - datetime.strptime(checkin_date, "%Y-%m-%d")).days
    guest_groups = parse_guest_groups(args.guest_groups, args.guests)
    all_records: list[ListingRecord] = []
    recommendations: list[PricingRecommendation] = []

    for guest_group in guest_groups:
        records = await scrape_search_results(
            location=args.location,
            checkin_date=checkin_date,
            checkout_date=checkout_date,
            guests=guest_group,
            max_pages=args.max_pages,
            headless=args.headless,
            timeout_ms=args.timeout_ms,
            proxy=args.proxy,
            own_profiles=own_profiles,
            include_own_listings=args.include_own_listings,
        )
        all_records.extend(records)
        recommendations.append(
            build_pricing_recommendation(
                records,
                target_capacity=guest_group,
                nights=nights,
                top_n=max(args.line_max_items, 5),
            )
        )

    deduped_records: dict[tuple[str, int | None], ListingRecord] = {}
    for record in all_records:
        deduped_records[(record.listing_id, record.search_guests)] = record

    line_message = build_line_message(
        location=args.location,
        checkin_date=checkin_date,
        checkout_date=checkout_date,
        recommendations=recommendations,
        top_items=args.line_max_items,
    )

    json_path, csv_path = save_results(list(deduped_records.values()), args.output_dir)
    summary_path, line_message_path = save_pricing_outputs(recommendations, line_message, args.output_dir)

    if args.line_push:
        token = args.line_channel_access_token or os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
        user_id = args.line_user_id or os.getenv("LINE_USER_ID")
        if not token or not user_id:
            raise ValueError(
                "LINE push requested but LINE_CHANNEL_ACCESS_TOKEN and LINE_USER_ID are not set."
            )
        send_line_push_message(token, user_id, line_message)

    return {
        "records": list(deduped_records.values()),
        "recommendations": recommendations,
        "json_path": json_path,
        "csv_path": csv_path,
        "summary_path": summary_path,
        "line_message_path": line_message_path,
        "guest_groups": guest_groups,
        "own_profiles": own_profiles,
        "line_message": line_message,
    }


async def main() -> None:
    args = parse_args()
    configure_logging(args.verbose)
    results = await run_pipeline(args)

    LOGGER.info("Scraped %s unique records across guest groups %s.", len(results["records"]), results["guest_groups"])
    LOGGER.info("Configured %s of your own listings for exclusion and band matching.", len(results["own_profiles"]))
    LOGGER.info("JSON saved to %s", results["json_path"].resolve())
    LOGGER.info("CSV saved to %s", results["csv_path"].resolve())
    LOGGER.info("Pricing summary saved to %s", results["summary_path"].resolve())
    LOGGER.info("LINE message saved to %s", results["line_message_path"].resolve())


if __name__ == "__main__":
    asyncio.run(main())
