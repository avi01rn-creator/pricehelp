import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from airbnb_competitor_scraper import (
    DEFAULT_LOCATION,
    PricingRecommendation,
    build_line_message,
    format_currency,
)
from market_fusion_engine import PricingInput, run_engine

try:
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.responses import JSONResponse
except ModuleNotFoundError:  # pragma: no cover - allows local logic tests before deps install
    FastAPI = None
    Header = None
    Request = Any
    JSONResponse = dict

    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: str) -> None:
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail


LOGGER = logging.getLogger("line_bot_server")
CARD_BG = "#0F172A"
CARD_PANEL = "#111827"
CARD_BORDER = "#334155"
ACCENT = "#22C55E"
MUTED = "#94A3B8"
WARNING = "#F59E0B"
TEXT = "#F8FAFC"


@dataclass
class ConversationState:
    step: str | None = None
    location: str | None = None
    guests: int | None = None
    room_type: str | None = None
    updated_at: float = 0.0


STATE_BY_USER: dict[str, ConversationState] = {}


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def validate_signature(body: bytes, signature: str | None, channel_secret: str) -> None:
    if not signature:
        raise HTTPException(status_code=400, detail="Missing x-line-signature header.")
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=400, detail="Invalid LINE signature.")


def reply_message(reply_token: str, messages: list[dict[str, Any]], channel_access_token: str) -> None:
    payload = {"replyToken": reply_token, "messages": messages}
    request = urllib.request.Request(
        "https://api.line.me/v2/bot/message/reply",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {channel_access_token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20):
        return


def push_messages(user_id: str, messages: list[dict[str, Any]], channel_access_token: str) -> None:
    payload = {"to": user_id, "messages": messages}
    request = urllib.request.Request(
        "https://api.line.me/v2/bot/message/push",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {channel_access_token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30):
        return


def push_text(user_id: str, text: str, channel_access_token: str) -> None:
    push_messages(user_id, [{"type": "text", "text": text[:5000]}], channel_access_token)


def get_state(user_id: str) -> ConversationState:
    state = STATE_BY_USER.get(user_id)
    if state is None:
        state = ConversationState(updated_at=time.time())
        STATE_BY_USER[user_id] = state
    return state


def reset_state(user_id: str) -> None:
    STATE_BY_USER[user_id] = ConversationState(updated_at=time.time())


def help_text() -> str:
    return (
        "Pricing bot commands\n"
        "analyze\n"
        "analyze | location | guests | room type\n"
        "quick osaka 6 apartment\n"
        "Default stay window: live 1-night search (today to tomorrow) unless overridden\n"
        "cancel\n"
        "help"
    )


def resolve_stay_window(now: datetime | None = None) -> tuple[str, str]:
    use_live_dates = os.getenv("USE_LIVE_DATES", "true").lower() != "false"
    if not use_live_dates:
        return (
            os.getenv("DEFAULT_CHECKIN_DATE", "2026-05-10"),
            os.getenv("DEFAULT_CHECKOUT_DATE", "2026-05-13"),
        )

    tokyo_now = now or datetime.now(ZoneInfo("Asia/Tokyo"))
    stay_nights = max(1, int(os.getenv("LIVE_STAY_NIGHTS", "1")))
    checkin = tokyo_now.date().isoformat()
    checkout = (tokyo_now.date() + timedelta(days=stay_nights)).isoformat()
    return checkin, checkout


def parse_quick_command(text: str) -> tuple[str, int, str] | None:
    lowered = text.strip()
    if "|" in lowered and lowered.lower().startswith("analyze"):
        parts = [part.strip() for part in lowered.split("|")]
        if len(parts) >= 4:
            location = parts[1]
            guests = int(parts[2])
            room_type = parts[3]
            return location, guests, room_type

    tokens = lowered.split()
    if len(tokens) >= 4 and tokens[0].lower() == "quick":
        guests = int(tokens[-2])
        room_type = tokens[-1]
        location = " ".join(tokens[1:-2])
        return location, guests, room_type
    return None


def build_args(location: str, guests: int) -> argparse.Namespace:
    checkin_date, checkout_date = resolve_stay_window()
    return argparse.Namespace(
        location=location,
        checkin_date=checkin_date,
        checkout_date=checkout_date,
        guests=guests,
        guest_groups=str(guests),
        max_pages=int(os.getenv("DEFAULT_MAX_PAGES", "2")),
        output_dir=os.getenv("OUTPUT_DIR", "outputs"),
        headless=os.getenv("HEADLESS", "true").lower() != "false",
        timeout_ms=int(os.getenv("TIMEOUT_MS", "45000")),
        proxy=os.getenv("HTTP_PROXY") or os.getenv("http_proxy"),
        verbose=os.getenv("VERBOSE", "false").lower() == "true",
        include_own_listings=False,
        line_push=False,
        line_channel_access_token=None,
        line_user_id=None,
        line_max_items=int(os.getenv("LINE_MAX_ITEMS", "3")),
    )


def build_market_input(location: str, guests: int, room_type: str) -> PricingInput:
    checkin, checkout = resolve_stay_window()
    mapped_type = "apartment"
    lowered = room_type.lower()
    if "hotel" in lowered:
        mapped_type = "hotel"
    elif "ryokan" in lowered:
        mapped_type = "ryokan"
    elif "private" in lowered:
        mapped_type = "private_room"
    return PricingInput(
        location=location,
        checkin=checkin,
        checkout=checkout,
        guests=guests,
        target_property_type=mapped_type,
        base_price=float(os.getenv("BASE_PRICE", "12000")),
        max_pages=int(os.getenv("DEFAULT_MAX_PAGES", "2")),
        booked=os.getenv("BOOKED", "false").lower() == "true",
        headless=os.getenv("HEADLESS", "true").lower() != "false",
        timeout_ms=int(os.getenv("TIMEOUT_MS", "45000")),
        output_dir=os.getenv("OUTPUT_DIR", "outputs/market_fusion"),
        total_units=int(os.getenv("TOTAL_UNITS", "10")),
        empty_units=int(os.getenv("EMPTY_UNITS", "5")),
        recent_bookings_7d=int(os.getenv("RECENT_BOOKINGS_7D", "0")),
        beds24_token=os.getenv("BEDS24_TOKEN"),
        beds24_property_ids=[item.strip() for item in os.getenv("BEDS24_PROPERTY_IDS", "").split(",") if item.strip()] or None,
        beds24_base_url=os.getenv("BEDS24_BASE_URL", "https://beds24.com/api/v2"),
        beds24_room_ids=[item.strip() for item in os.getenv("BEDS24_ROOM_IDS", "").split(",") if item.strip()] or None,
    )


def action_color(action: str) -> str:
    lowered = action.lower()
    if "aggressive" in lowered or "premium" in lowered:
        return WARNING
    if "competitive" in lowered:
        return ACCENT
    return "#38BDF8"


def confidence_color(label: str) -> str:
    lowered = label.lower()
    if lowered == "high":
        return ACCENT
    if lowered == "medium":
        return WARNING
    return "#F97316"


def metric_box(label: str, value: str, color: str = TEXT) -> dict[str, Any]:
    return {
        "type": "box",
        "layout": "vertical",
        "backgroundColor": CARD_PANEL,
        "cornerRadius": "12px",
        "paddingAll": "10px",
        "flex": 1,
        "contents": [
            {"type": "text", "text": label, "size": "xs", "color": MUTED},
            {"type": "text", "text": value, "size": "sm", "weight": "bold", "color": color, "wrap": True},
        ],
    }


def competitor_row(competitor: dict[str, Any]) -> dict[str, Any]:
    title = (competitor.get("title") or competitor.get("listing_id") or "Competitor")[:58]
    subtitle = f"{competitor.get('capacity') or '?'}p"
    if competitor.get("rating") is not None:
        subtitle += f"  |  {competitor['rating']}"
    return {
        "type": "box",
        "layout": "vertical",
        "spacing": "xs",
        "paddingAll": "10px",
        "backgroundColor": CARD_PANEL,
        "cornerRadius": "12px",
        "contents": [
            {"type": "text", "text": title, "size": "sm", "weight": "bold", "color": TEXT, "wrap": True},
            {
                "type": "box",
                "layout": "baseline",
                "spacing": "md",
                "contents": [
                    {"type": "text", "text": subtitle, "size": "xs", "color": MUTED, "flex": 3, "wrap": True},
                    {
                        "type": "text",
                        "text": format_currency(competitor.get("price_per_night")),
                        "size": "xs",
                        "color": ACCENT,
                        "weight": "bold",
                        "flex": 2,
                        "align": "end",
                    },
                ],
            },
        ],
    }


def build_flex_bubble(
    *,
    location: str,
    checkin_date: str,
    checkout_date: str,
    room_type: str,
    recommendation: PricingRecommendation,
    top_items: int,
) -> dict[str, Any]:
    competitors = recommendation.top_competitors[:top_items]
    body_contents: list[dict[str, Any]] = [
        {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "16px",
            "backgroundColor": CARD_BG,
            "contents": [
                {"type": "text", "text": "Pricing Helper", "size": "xs", "color": ACCENT, "weight": "bold"},
                {
                    "type": "text",
                    "text": f"{recommendation.guest_group} guests | {room_type.title()}",
                    "size": "xl",
                    "weight": "bold",
                    "color": TEXT,
                    "wrap": True,
                    "margin": "md",
                },
                {"type": "text", "text": location, "size": "sm", "color": MUTED, "wrap": True, "margin": "sm"},
                {
                    "type": "text",
                    "text": f"{checkin_date} to {checkout_date}",
                    "size": "xs",
                    "color": MUTED,
                    "margin": "sm",
                },
                {
                    "type": "box",
                    "layout": "horizontal",
                    "spacing": "sm",
                    "margin": "lg",
                    "contents": [
                        metric_box("Median", format_currency(recommendation.median_price), ACCENT),
                        metric_box("Comps", str(recommendation.comparable_count), TEXT),
                    ],
                },
                {
                    "type": "box",
                    "layout": "horizontal",
                    "spacing": "sm",
                    "margin": "sm",
                    "contents": [
                        metric_box("Range Low", format_currency(recommendation.min_price)),
                        metric_box("Range High", format_currency(recommendation.max_price)),
                    ],
                },
                {
                    "type": "box",
                    "layout": "horizontal",
                    "spacing": "sm",
                    "margin": "sm",
                    "contents": [
                        metric_box("Confidence", recommendation.confidence_label.title(), confidence_color(recommendation.confidence_label)),
                        metric_box("Priced", str(recommendation.priced_listing_count), TEXT),
                    ],
                },
                {
                    "type": "box",
                    "layout": "vertical",
                    "margin": "lg",
                    "paddingAll": "12px",
                    "backgroundColor": CARD_PANEL,
                    "cornerRadius": "14px",
                    "contents": [
                        {"type": "text", "text": "Suggested Band", "size": "xs", "color": MUTED},
                        {
                            "type": "text",
                            "text": f"{format_currency(recommendation.suggested_floor)} - {format_currency(recommendation.suggested_ceiling)}",
                            "size": "md",
                            "weight": "bold",
                            "color": TEXT,
                            "wrap": True,
                            "margin": "sm",
                        },
                        {
                            "type": "text",
                            "text": recommendation.action.title(),
                            "size": "sm",
                            "weight": "bold",
                            "color": action_color(recommendation.action),
                            "margin": "sm",
                        },
                        {
                            "type": "text",
                            "text": recommendation.notes,
                            "size": "xs",
                            "color": MUTED,
                            "wrap": True,
                            "margin": "sm",
                        },
                    ],
                },
                {
                    "type": "box",
                    "layout": "vertical",
                    "margin": "lg",
                    "paddingAll": "12px",
                    "backgroundColor": CARD_PANEL,
                    "cornerRadius": "14px",
                    "contents": [{"type": "text", "text": "Research Notes", "size": "xs", "color": MUTED}],
                },
            ],
        }
    ]

    body_contents[0]["contents"][-1]["contents"].extend(
        {
            "type": "text",
            "text": f"- {fact}",
            "size": "xs",
            "color": TEXT,
            "wrap": True,
            "margin": "sm",
        }
        for fact in recommendation.research_summary
    )

    if competitors:
        competitor_boxes = [{"type": "text", "text": "Closest Competitors", "size": "sm", "weight": "bold", "color": TEXT}]
        competitor_boxes.extend(competitor_row(competitor) for competitor in competitors)
        body_contents[0]["contents"].append(
            {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "margin": "lg",
                "contents": competitor_boxes,
            }
        )

    return {
        "type": "bubble",
        "size": "giga",
        "body": body_contents[0],
        "styles": {
            "body": {"backgroundColor": CARD_BG},
            "footer": {"separator": False},
        },
    }


def build_line_report_messages(results: dict[str, Any], room_type: str, top_items: int = 3) -> list[dict[str, Any]]:
    requested_location = results.get("location") or DEFAULT_LOCATION
    checkin_date = os.getenv("DEFAULT_CHECKIN_DATE", "2026-05-10")
    checkout_date = os.getenv("DEFAULT_CHECKOUT_DATE", "2026-05-13")
    recommendations = results["recommendations"]
    bubbles = [
        build_flex_bubble(
            location=requested_location,
            checkin_date=checkin_date,
            checkout_date=checkout_date,
            room_type=room_type,
            recommendation=recommendation,
            top_items=top_items,
        )
        for recommendation in recommendations
    ]
    flex_message = {
        "type": "flex",
        "altText": f"Airbnb pricing digest for {requested_location}",
        "contents": {"type": "carousel", "contents": bubbles[:10]},
    }
    return [flex_message]


def build_market_fusion_flex(payload: dict[str, Any], room_type: str) -> dict[str, Any]:
    pricing = payload["pricing"]
    market = payload["market"]
    google = payload["google_signals"]
    ota_breakdown = payload["ota_breakdown"]
    location = payload["input"]["location"]
    checkin = payload["input"]["checkin"]
    checkout = payload["input"]["checkout"]
    guests = payload["input"]["guests"]
    return {
        "type": "flex",
        "altText": f"Market snapshot for {location}",
        "contents": {
            "type": "bubble",
            "size": "giga",
            "body": {
                "type": "box",
                "layout": "vertical",
                "paddingAll": "16px",
                "backgroundColor": CARD_BG,
                "contents": [
                    {"type": "text", "text": "Market Fusion", "size": "xs", "color": ACCENT, "weight": "bold"},
                    {
                        "type": "text",
                        "text": f"{guests} guests | {room_type.title()}",
                        "size": "xl",
                        "weight": "bold",
                        "color": TEXT,
                        "wrap": True,
                        "margin": "md",
                    },
                    {"type": "text", "text": location, "size": "sm", "color": MUTED, "wrap": True, "margin": "sm"},
                    {"type": "text", "text": f"{checkin} to {checkout}", "size": "xs", "color": MUTED, "margin": "sm"},
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "spacing": "sm",
                        "margin": "lg",
                    "contents": [
                        metric_box("Suggested", f"¥{pricing['suggested_price']:,}", ACCENT),
                        metric_box("Confidence", pricing["confidence"].title(), confidence_color(pricing["confidence"])),
                    ],
                },
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "spacing": "sm",
                        "margin": "sm",
                        "contents": [
                            metric_box("Floor", "n/a" if market["floor"] is None else f"¥{int(market['floor']):,}"),
                            metric_box("Ceiling", "n/a" if market["ceiling"] is None else f"¥{int(market['ceiling']):,}"),
                        ],
                    },
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "spacing": "sm",
                        "margin": "sm",
                        "contents": [
                            metric_box("Vacancy", pricing["vacancy_pressure"].title(), WARNING if pricing["vacancy_pressure"] != "low" else ACCENT),
                            metric_box("Velocity", pricing["booking_velocity"].title(), TEXT),
                        ],
                    },
                    {
                        "type": "box",
                        "layout": "vertical",
                        "margin": "lg",
                        "paddingAll": "12px",
                        "backgroundColor": CARD_PANEL,
                        "cornerRadius": "14px",
                        "contents": [
                            {"type": "text", "text": "Suggested Range", "size": "xs", "color": MUTED},
                            {
                                "type": "text",
                                "text": f"¥{pricing['range'][0]:,} - ¥{pricing['range'][1]:,}",
                                "size": "md",
                                "weight": "bold",
                                "color": TEXT,
                                "wrap": True,
                                "margin": "sm",
                            },
                            {
                                "type": "text",
                                "text": pricing["reason"],
                                "size": "xs",
                                "color": MUTED,
                                "wrap": True,
                                "margin": "sm",
                            },
                        ],
                    },
                    {
                        "type": "box",
                        "layout": "vertical",
                        "margin": "lg",
                        "paddingAll": "12px",
                        "backgroundColor": CARD_PANEL,
                        "cornerRadius": "14px",
                        "contents": [{"type": "text", "text": "Research Notes", "size": "xs", "color": MUTED}],
                    },
                    {
                        "type": "box",
                        "layout": "vertical",
                        "margin": "lg",
                        "paddingAll": "12px",
                        "backgroundColor": CARD_PANEL,
                        "cornerRadius": "14px",
                        "contents": [{"type": "text", "text": "OTA Breakdown", "size": "xs", "color": MUTED}],
                    },
                ],
            },
        },
    }


def build_market_fusion_messages(payload: dict[str, Any], room_type: str) -> list[dict[str, Any]]:
    flex = build_market_fusion_flex(payload, room_type)
    flex["contents"]["body"]["contents"][-2]["contents"].extend(
        {
            "type": "text",
            "text": f"- {line}",
            "size": "xs",
            "color": TEXT,
            "wrap": True,
            "margin": "sm",
        }
        for line in [
            f"Google trend: {payload['google_signals']['trend']} ({payload['google_signals']['score']})",
            f"Core comps: {payload['market']['core']}",
            f"Functional comps: {payload['market']['functional']}",
            f"Market comps: {payload['market']['market']}",
            f"Priced listings usable: {payload['market']['priced_total']}",
            f"Vacancy pressure: {payload['pricing']['vacancy_pressure']}",
            f"Booking velocity: {payload['pricing']['booking_velocity']}",
        ]
    )
    beds24 = payload.get("beds24")
    if beds24:
        scope_label = beds24.get("scope_label") or "selected rooms"
        empty_units = beds24.get("empty_units")
        total_units = beds24.get("total_units")
        availability_confident = beds24.get("availability_confident")
        flex["contents"]["body"]["contents"][-2]["contents"].extend(
            {
                "type": "text",
                "text": (
                    f"- Beds24 open units ({scope_label}): {empty_units}/{total_units}"
                    if availability_confident and empty_units is not None and total_units is not None
                    else f"- Beds24 open units ({scope_label}): availability unclear"
                ),
                "size": "xs",
                "color": TEXT,
                "wrap": True,
                "margin": "sm",
            }
            for _ in [0]
        )
        flex["contents"]["body"]["contents"][-2]["contents"].extend(
            {
                "type": "text",
                "text": f"- Beds24 recent bookings 7d: {beds24['recent_bookings_7d']}",
                "size": "xs",
                "color": TEXT,
                "wrap": True,
                "margin": "sm",
            }
            for _ in [0]
        )
    ota_box = flex["contents"]["body"]["contents"][-1]["contents"]
    for source in ("airbnb", "booking", "agoda", "trip", "rakuten"):
        avg = payload["ota_breakdown"].get(f"{source}_avg")
        count = payload["ota_breakdown"].get(f"{source}_count")
        priced_count = payload["ota_breakdown"].get(f"{source}_priced_count")
        if avg is None and not count and not priced_count:
            continue
        text = f"- {source.title()}: "
        if avg is not None:
            text += f"¥{int(avg):,}"
        else:
            text += "price unavailable"
        if count is not None:
            text += f" ({priced_count or 0}/{count} priced)"
        ota_box.append({"type": "text", "text": text, "size": "xs", "color": TEXT, "wrap": True, "margin": "sm"})
    return [flex]


def filter_recommendations_for_room_type(results: dict[str, Any], room_type: str) -> str:
    room_type_label = room_type.strip().lower()
    recommendations = results["recommendations"]
    requested_location = results.get("location") or DEFAULT_LOCATION
    message = build_line_message(
        location=requested_location,
        checkin_date=os.getenv("DEFAULT_CHECKIN_DATE", "2026-05-10"),
        checkout_date=os.getenv("DEFAULT_CHECKOUT_DATE", "2026-05-13"),
        recommendations=recommendations,
        top_items=3,
    )
    return f"Requested room type: {room_type_label}\n\n{message}"


async def run_analysis_and_push(user_id: str, location: str, guests: int, room_type: str, token: str) -> None:
    try:
        market_input = build_market_input(location, guests, room_type)
        payload = await run_engine(market_input)
        messages = build_market_fusion_messages(payload, room_type)
        push_messages(user_id, messages, token)
    except Exception as exc:
        LOGGER.exception("Analysis failed for user %s", user_id)
        push_text(user_id, f"Pricing analysis failed: {exc}", token)


def handle_text_message(user_id: str, text: str) -> tuple[str, bool, dict[str, Any] | None]:
    state = get_state(user_id)
    state.updated_at = time.time()
    normalized = text.strip()
    lowered = normalized.lower()

    if lowered in {"help", "menu"}:
        reset_state(user_id)
        return help_text(), False, None

    if lowered == "cancel":
        reset_state(user_id)
        return "Canceled. Send 'analyze' to start again.", False, None

    quick = parse_quick_command(normalized)
    if quick is not None:
        location, guests, room_type = quick
        reset_state(user_id)
        return (
            f"Running pricing analysis for {location} | {guests} guests | {room_type}. I will push the report shortly.",
            True,
            {"location": location, "guests": guests, "room_type": room_type},
        )

    if lowered == "analyze":
        state.step = "location"
        return "Send the property location or address.", False, None

    if state.step == "location":
        state.location = normalized
        state.step = "guests"
        return "How many guests does this room fit?", False, None

    if state.step == "guests":
        try:
            state.guests = int(re.sub(r"[^0-9]", "", normalized))
        except ValueError:
            return "Please send guests as a number, for example: 6", False, None
        state.step = "room_type"
        return "What room type should I compare? apartment, hotel, or private room?", False, None

    if state.step == "room_type":
        state.room_type = normalized
        location = state.location or DEFAULT_LOCATION
        guests = state.guests or 6
        room_type = state.room_type
        reset_state(user_id)
        return (
            f"Running pricing analysis for {location} | {guests} guests | {room_type}. I will push the report shortly.",
            True,
            {"location": location, "guests": guests, "room_type": room_type},
        )

    return "Send 'analyze' to start or 'help' to see commands.", False, None


if FastAPI is not None:
    app = FastAPI(title="LINE Airbnb Pricing Bot")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(request: Request, x_line_signature: str | None = Header(default=None)) -> JSONResponse:
        channel_secret = os.getenv("LINE_CHANNEL_SECRET")
        channel_access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
        LOGGER.info(
            "Webhook hit | secret_present=%s | token_present=%s | signature_present=%s",
            bool(channel_secret),
            bool(channel_access_token),
            bool(x_line_signature),
        )
        if not channel_secret or not channel_access_token:
            LOGGER.error("Missing LINE channel configuration in server environment.")
            raise HTTPException(status_code=500, detail="Missing LINE_CHANNEL_SECRET or LINE_CHANNEL_ACCESS_TOKEN.")

        body = await request.body()
        try:
            validate_signature(body, x_line_signature, channel_secret)
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            LOGGER.exception("Webhook validation/parsing failed.")
            raise

        for event in payload.get("events", []):
            if event.get("type") != "message":
                continue
            if event.get("message", {}).get("type") != "text":
                continue

            user_id = event.get("source", {}).get("userId")
            reply_token = event.get("replyToken")
            if not user_id or not reply_token:
                continue

            text = event["message"]["text"]
            reply_text, should_run, analysis_input = handle_text_message(user_id, text)
            try:
                reply_message(reply_token, [{"type": "text", "text": reply_text[:5000]}], channel_access_token)
            except urllib.error.HTTPError as exc:
                body_text = exc.read().decode("utf-8", errors="replace")
                LOGGER.error("LINE reply failed: %s %s", exc.code, body_text)
                raise HTTPException(status_code=502, detail="Failed to reply to LINE.")
            except Exception:
                LOGGER.exception("Unexpected error while replying to LINE.")
                raise

            if should_run and analysis_input is not None:
                asyncio.create_task(
                    run_analysis_and_push(
                        user_id=user_id,
                        location=analysis_input["location"],
                        guests=analysis_input["guests"],
                        room_type=analysis_input["room_type"],
                        token=channel_access_token,
                    )
                )

        return JSONResponse({"ok": True})
else:
    app = None
