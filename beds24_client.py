from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any


DEFAULT_BEDS24_BASE_URL = "https://beds24.com/api/v2"


@dataclass
class Beds24Summary:
    total_units: int
    empty_units: int | None
    recent_bookings_7d: int
    occupancy_ratio: float | None
    property_count: int
    room_count: int
    availability_confident: bool
    scope_label: str | None = None


def extract_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict):
            nested = data.get("items")
            if isinstance(nested, list):
                return [row for row in nested if isinstance(row, dict)]
    return []


def parse_iso_date(value: Any) -> date | None:
    if not value:
        return None
    text = str(value)
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[: len(fmt)], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def extract_room_rows(properties_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rooms: list[dict[str, Any]] = []
    for property_row in properties_rows:
        for key in ("rooms", "roomTypes", "units"):
            value = property_row.get(key)
            if isinstance(value, list):
                rooms.extend(row for row in value if isinstance(row, dict))
    return rooms


def extract_room_id(row: dict[str, Any]) -> str | None:
    for key in ("roomId", "roomID", "id", "unitId"):
        value = row.get(key)
        if value is not None:
            return str(value)
    return None


def is_available_calendar_entry(entry: dict[str, Any]) -> bool:
    for key in ("available", "availability", "numAvail", "roomsAvail"):
        value = entry.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value > 0
    status = str(entry.get("status", "")).lower()
    if status in {"booked", "closed", "unavailable"}:
        return False
    if status in {"available", "open"}:
        return True
    return True


def iter_availability_entries(room_row: dict[str, Any]) -> list[dict[str, Any]]:
    entries_out: list[dict[str, Any]] = []
    for key in ("calendar", "dates", "availability"):
        entries = room_row.get(key)
        if isinstance(entries, list):
            entries_out.extend(entry for entry in entries if isinstance(entry, dict))
        elif isinstance(entries, dict):
            for entry_date, value in entries.items():
                if isinstance(value, dict):
                    entry = dict(value)
                    entry.setdefault("date", entry_date)
                    entries_out.append(entry)
                else:
                    entries_out.append({"date": entry_date, "available": value})
    return entries_out


def interpret_entry_availability(entry: dict[str, Any]) -> bool | None:
    for key in ("available", "availability", "numAvail", "roomsAvail", "canStay"):
        value = entry.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value > 0
    for key in ("booked", "closed", "unavailable"):
        value = entry.get(key)
        if isinstance(value, bool):
            return not value
        if isinstance(value, (int, float)):
            return value <= 0
    status = str(entry.get("status", "")).strip().lower()
    if status in {"booked", "closed", "unavailable"}:
        return False
    if status in {"available", "open"}:
        return True
    return None


def room_is_available_for_stay(room_row: dict[str, Any], checkin: date, checkout: date) -> bool | None:
    relevant_statuses: list[bool] = []
    for entry in iter_availability_entries(room_row):
        entry_date = parse_iso_date(entry.get("date"))
        if entry_date and checkin <= entry_date < checkout:
            interpreted = interpret_entry_availability(entry)
            if interpreted is not None:
                relevant_statuses.append(interpreted)
    if relevant_statuses:
        return all(relevant_statuses)
    available = room_row.get("available")
    if isinstance(available, bool):
        return available
    if isinstance(available, (int, float)):
        return available > 0
    return None


def count_recent_bookings(bookings_rows: list[dict[str, Any]], today: date) -> int:
    threshold = today.toordinal() - 7
    count = 0
    for booking in bookings_rows:
        booking_date = None
        for key in ("bookingTime", "created", "createdAt", "bookedAt", "bookingDate"):
            booking_date = parse_iso_date(booking.get(key))
            if booking_date:
                break
        if booking_date and booking_date.toordinal() >= threshold:
            count += 1
    return count


def filter_rows_by_room_ids(rows: list[dict[str, Any]], room_ids: list[str] | None) -> list[dict[str, Any]]:
    if not room_ids:
        return rows
    wanted = {str(room_id) for room_id in room_ids}
    filtered: list[dict[str, Any]] = []
    for row in rows:
        row_room_id = extract_room_id(row)
        if row_room_id and row_room_id in wanted:
            filtered.append(row)
            continue
        if isinstance(row.get("rooms"), list):
            nested_rooms = [room for room in row["rooms"] if isinstance(room, dict) and extract_room_id(room) in wanted]
            if nested_rooms:
                cloned = dict(row)
                cloned["rooms"] = nested_rooms
                filtered.append(cloned)
    return filtered


def summarize_beds24_payloads(
    *,
    properties_payload: Any,
    availability_payload: Any,
    bookings_payload: Any,
    checkin: str,
    checkout: str,
    today: date | None = None,
    room_ids: list[str] | None = None,
    scope_label: str | None = None,
) -> Beds24Summary:
    today = today or date.today()
    checkin_date = datetime.strptime(checkin, "%Y-%m-%d").date()
    checkout_date = datetime.strptime(checkout, "%Y-%m-%d").date()

    properties_rows = extract_rows(properties_payload)
    availability_rows = extract_rows(availability_payload)
    bookings_rows = extract_rows(bookings_payload)
    properties_rows = filter_rows_by_room_ids(properties_rows, room_ids)
    availability_rows = filter_rows_by_room_ids(availability_rows, room_ids)
    bookings_rows = filter_rows_by_room_ids(bookings_rows, room_ids)

    room_rows = extract_room_rows(properties_rows)
    total_units = len(room_rows)
    if not total_units:
        total_units = len(availability_rows)

    empty_units: int | None = None
    availability_values: list[bool] = []
    if availability_rows:
        for row in availability_rows:
            availability = room_is_available_for_stay(row, checkin_date, checkout_date)
            if availability is not None:
                availability_values.append(availability)
        if availability_values:
            empty_units = sum(1 for value in availability_values if value)

    recent_bookings = count_recent_bookings(bookings_rows, today)
    occupancy_ratio: float | None = None
    if total_units > 0 and empty_units is not None:
        occupied_units = max(0, total_units - empty_units)
        occupancy_ratio = round(occupied_units / total_units, 4)

    return Beds24Summary(
        total_units=total_units,
        empty_units=empty_units,
        recent_bookings_7d=recent_bookings,
        occupancy_ratio=occupancy_ratio,
        property_count=len(properties_rows),
        room_count=len(room_rows) if room_rows else len(availability_rows),
        availability_confident=bool(availability_values),
        scope_label=scope_label,
    )


class Beds24Client:
    def __init__(self, token: str, base_url: str = DEFAULT_BEDS24_BASE_URL, min_interval_seconds: float = 5.0) -> None:
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.min_interval_seconds = min_interval_seconds
        self._last_call_at = 0.0

    async def _request_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        elapsed = time.monotonic() - self._last_call_at
        if elapsed < self.min_interval_seconds:
            await asyncio.sleep(self.min_interval_seconds - elapsed)

        url = f"{self.base_url}{path}"
        if params:
            encoded = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if encoded:
                url = f"{url}?{encoded}"

        def do_request() -> Any:
            request = urllib.request.Request(
                url,
                headers={
                    "token": self.token,
                    "Accept": "application/json",
                },
                method="GET",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            payload = await asyncio.to_thread(do_request)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Beds24 request failed ({exc.code}) for {path}: {body}") from exc
        finally:
            self._last_call_at = time.monotonic()

        return payload

    async def fetch_properties(self, property_ids: list[str] | None = None) -> Any:
        params = {"propertyId": ",".join(property_ids) if property_ids else None}
        return await self._request_json("/properties", params=params)

    async def fetch_room_availability(self, checkin: str, checkout: str, property_ids: list[str] | None = None) -> Any:
        params = {
            "from": checkin,
            "to": checkout,
            "propertyId": ",".join(property_ids) if property_ids else None,
        }
        return await self._request_json("/inventory/rooms/availability", params=params)

    async def fetch_recent_bookings(self, from_date: str, to_date: str, property_ids: list[str] | None = None) -> Any:
        params = {
            "from": from_date,
            "to": to_date,
            "propertyId": ",".join(property_ids) if property_ids else None,
        }
        return await self._request_json("/bookings", params=params)

    async def fetch_summary(
        self,
        checkin: str,
        checkout: str,
        property_ids: list[str] | None = None,
        room_ids: list[str] | None = None,
        scope_label: str | None = None,
    ) -> Beds24Summary:
        today = date.today()
        bookings_from = date.fromordinal(today.toordinal() - 7).isoformat()
        properties = await self.fetch_properties(property_ids=property_ids)
        availability = await self.fetch_room_availability(checkin, checkout, property_ids=property_ids)
        bookings = await self.fetch_recent_bookings(bookings_from, today.isoformat(), property_ids=property_ids)
        return summarize_beds24_payloads(
            properties_payload=properties,
            availability_payload=availability,
            bookings_payload=bookings,
            checkin=checkin,
            checkout=checkout,
            today=today,
            room_ids=room_ids,
            scope_label=scope_label,
        )


def serialize_beds24_summary(summary: Beds24Summary | None) -> dict[str, Any] | None:
    return asdict(summary) if summary else None
