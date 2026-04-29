from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Beds24RoomConfig:
    name: str
    room_id: str
    guest_capacity: int | None = None


@dataclass(frozen=True)
class Beds24PropertyConfig:
    name: str
    property_id: str
    rooms: tuple[Beds24RoomConfig, ...]


BEDS24_PROPERTIES: tuple[Beds24PropertyConfig, ...] = (
    Beds24PropertyConfig(
        name="Namba Hara Apartment - hotel license",
        property_id="184937",
        rooms=(
            Beds24RoomConfig(name="401", room_id="404705", guest_capacity=8),
            Beds24RoomConfig(name="403", room_id="404708", guest_capacity=5),
            Beds24RoomConfig(name="405", room_id="400226", guest_capacity=6),
            Beds24RoomConfig(name="406", room_id="400224", guest_capacity=6),
            Beds24RoomConfig(name="502", room_id="400229", guest_capacity=6),
            Beds24RoomConfig(name="503", room_id="400227", guest_capacity=6),
            Beds24RoomConfig(name="505", room_id="400228", guest_capacity=6),
            Beds24RoomConfig(name="703", room_id="400225", guest_capacity=10),
            Beds24RoomConfig(name="803", room_id="404706", guest_capacity=6),
            Beds24RoomConfig(name="805", room_id="404707", guest_capacity=8),
            Beds24RoomConfig(name="safe zone", room_id="408255"),
        ),
    ),
    Beds24PropertyConfig(
        name="Grand PIA 16ppl",
        property_id="304007",
        rooms=(
            Beds24RoomConfig(name="PIA Combined", room_id="633768"),
        ),
    ),
    Beds24PropertyConfig(
        name="Grand Pia 2",
        property_id="256437",
        rooms=(
            Beds24RoomConfig(name="Pia 3F", room_id="540929"),
            Beds24RoomConfig(name="Pia 4F", room_id="568115"),
        ),
    ),
    Beds24PropertyConfig(
        name="Midosuji Base",
        property_id="288464",
        rooms=(
            Beds24RoomConfig(name="MB-IV202 /4ppl", room_id="602419"),
            Beds24RoomConfig(name="MB-X201 10ppl", room_id="602413"),
            Beds24RoomConfig(name="MB16", room_id="632156"),
        ),
    ),
)


def all_property_ids() -> list[str]:
    return [property_config.property_id for property_config in BEDS24_PROPERTIES]


def get_property_by_id(property_id: str) -> Beds24PropertyConfig | None:
    for property_config in BEDS24_PROPERTIES:
        if property_config.property_id == property_id:
            return property_config
    return None


def select_room_ids_for_guests(property_id: str, guests: int) -> list[str]:
    property_config = get_property_by_id(property_id)
    if property_config is None:
        return []
    matched = [
        room.room_id
        for room in property_config.rooms
        if room.guest_capacity is not None and abs(room.guest_capacity - guests) <= 1
    ]
    if matched:
        return matched
    matched = [
        room.room_id
        for room in property_config.rooms
        if room.guest_capacity is not None and abs(room.guest_capacity - guests) <= 2
    ]
    return matched
