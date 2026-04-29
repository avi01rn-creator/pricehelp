import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from line_bot_server import (
    build_market_fusion_messages,
    handle_text_message,
    parse_quick_command,
    reset_state,
    resolve_stay_window,
)


class LineBotServerTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_state("user-1")

    def test_parse_quick_command_pipe_format(self) -> None:
        parsed = parse_quick_command("analyze | Osaka | 6 | apartment")
        self.assertEqual(parsed, ("Osaka", 6, "apartment"))

    def test_analyze_conversation_flow(self) -> None:
        text, should_run, payload = handle_text_message("user-1", "analyze")
        self.assertIn("location", text.lower())
        self.assertFalse(should_run)
        self.assertIsNone(payload)

        text, should_run, payload = handle_text_message("user-1", "Sakuragawa Osaka")
        self.assertIn("guests", text.lower())
        self.assertFalse(should_run)

        text, should_run, payload = handle_text_message("user-1", "6")
        self.assertIn("room type", text.lower())
        self.assertFalse(should_run)

        text, should_run, payload = handle_text_message("user-1", "apartment")
        self.assertTrue(should_run)
        self.assertEqual(payload["guests"], 6)

    def test_build_market_fusion_messages_returns_flex(self) -> None:
        messages = build_market_fusion_messages(
            {
                "input": {
                    "location": "Sakuragawa, Naniwa-ku, Osaka, Japan",
                    "checkin": "2026-05-10",
                    "checkout": "2026-05-13",
                    "guests": 6,
                },
                "pricing": {
                    "suggested_price": 18500,
                    "confidence": "medium",
                    "range": [16000, 21000],
                    "reason": "Fallback to functional comps. Demand trending upward.",
                    "vacancy_pressure": "high",
                    "booking_velocity": "slow",
                },
                "market": {
                    "core": 3,
                    "functional": 18,
                    "market": 45,
                    "priced_core": 2,
                    "priced_functional": 8,
                    "priced_market": 11,
                    "priced_total": 13,
                    "floor": 3200,
                    "ceiling": 30000,
                },
                "ota_breakdown": {
                    "airbnb_avg": 19000,
                    "airbnb_count": 8,
                    "airbnb_priced_count": 4,
                    "booking_avg": 17000,
                    "booking_count": 5,
                    "booking_priced_count": 3,
                    "agoda_avg": 16500,
                    "agoda_count": 3,
                    "agoda_priced_count": 2,
                },
                "google_signals": {"trend": "up", "score": 72},
                "beds24": {
                    "total_units": 7,
                    "empty_units": None,
                    "recent_bookings_7d": 3,
                    "occupancy_ratio": None,
                    "property_count": 1,
                    "room_count": 7,
                    "availability_confident": False,
                    "scope_label": "6-guest room group",
                },
            },
            "apartment",
        )
        self.assertEqual(messages[0]["type"], "flex")
        self.assertEqual(messages[0]["contents"]["type"], "bubble")
        self.assertIn("Market Fusion", str(messages[0]))
        self.assertIn("availability unclear", str(messages[0]))

    def test_resolve_stay_window_uses_live_tokyo_dates_by_default(self) -> None:
        fake_now = datetime(2026, 4, 29, 21, 30, tzinfo=ZoneInfo("Asia/Tokyo"))
        with patch.dict("os.environ", {}, clear=False):
            checkin, checkout = resolve_stay_window(now=fake_now)
        self.assertEqual(checkin, "2026-04-29")
        self.assertEqual(checkout, "2026-04-30")


if __name__ == "__main__":
    unittest.main()
