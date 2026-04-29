import unittest

from datetime import date

from beds24_client import summarize_beds24_payloads
from beds24_property_config import select_room_ids_for_guests


class Beds24ClientTests(unittest.TestCase):
    def test_summarize_beds24_payloads(self) -> None:
        properties_payload = {
            "data": [
                {
                    "id": "p1",
                    "rooms": [{"id": "r1"}, {"id": "r2"}, {"id": "r3"}],
                }
            ]
        }
        availability_payload = {
            "data": [
                {"roomId": "r1", "calendar": [{"date": "2026-05-10", "available": 1}, {"date": "2026-05-11", "available": 1}]},
                {"roomId": "r2", "calendar": [{"date": "2026-05-10", "available": 0}, {"date": "2026-05-11", "available": 0}]},
                {"roomId": "r3", "calendar": [{"date": "2026-05-10", "available": 1}, {"date": "2026-05-11", "available": 1}]},
            ]
        }
        bookings_payload = {
            "data": [
                {"id": "b1", "createdAt": "2026-04-27T10:00:00"},
                {"id": "b2", "createdAt": "2026-04-20T10:00:00"},
            ]
        }
        summary = summarize_beds24_payloads(
            properties_payload=properties_payload,
            availability_payload=availability_payload,
            bookings_payload=bookings_payload,
            checkin="2026-05-10",
            checkout="2026-05-12",
            today=date(2026, 4, 29),
        )
        self.assertEqual(summary.total_units, 3)
        self.assertEqual(summary.empty_units, 2)
        self.assertEqual(summary.recent_bookings_7d, 1)
        self.assertTrue(summary.availability_confident)

    def test_summarize_beds24_payloads_filters_room_ids(self) -> None:
        properties_payload = {"data": [{"id": "p1", "rooms": [{"id": "r1"}, {"id": "r2"}]}]}
        availability_payload = {
            "data": [
                {"roomId": "r1", "calendar": [{"date": "2026-05-10", "available": 1}]},
                {"roomId": "r2", "calendar": [{"date": "2026-05-10", "available": 0}]},
            ]
        }
        bookings_payload = {"data": []}
        summary = summarize_beds24_payloads(
            properties_payload=properties_payload,
            availability_payload=availability_payload,
            bookings_payload=bookings_payload,
            checkin="2026-05-10",
            checkout="2026-05-11",
            today=date(2026, 4, 29),
            room_ids=["r2"],
        )
        self.assertEqual(summary.total_units, 1)
        self.assertEqual(summary.empty_units, 0)

    def test_summarize_beds24_payloads_marks_unclear_availability(self) -> None:
        properties_payload = {"data": [{"id": "p1", "rooms": [{"id": "r1"}, {"id": "r2"}]}]}
        availability_payload = {"data": [{"roomId": "r1"}, {"roomId": "r2"}]}
        bookings_payload = {"data": []}
        summary = summarize_beds24_payloads(
            properties_payload=properties_payload,
            availability_payload=availability_payload,
            bookings_payload=bookings_payload,
            checkin="2026-05-10",
            checkout="2026-05-11",
            today=date(2026, 4, 29),
            scope_label="6-guest room group",
        )
        self.assertIsNone(summary.empty_units)
        self.assertFalse(summary.availability_confident)
        self.assertEqual(summary.scope_label, "6-guest room group")

    def test_select_room_ids_for_guests(self) -> None:
        room_ids = select_room_ids_for_guests("184937", 6)
        self.assertIn("400224", room_ids)
        self.assertIn("404708", room_ids)


if __name__ == "__main__":
    unittest.main()
