import unittest

from market_fusion_engine import (
    GoogleTrendSignal,
    MarketMetrics,
    PricingDecision,
    PricingInput,
    UnifiedListing,
    infer_airbnb_nightly_price,
    infer_airbnb_property_type,
    infer_airbnb_rating,
    infer_airbnb_reviews,
    build_line_report,
    classify_ring,
    compute_market_metrics,
    compute_pricing_decision,
    deduplicate_listings,
    detail_priority,
    geocode_query_for_record,
    needs_detail_enrichment,
    normalize_listing_url,
)


class MarketFusionEngineTests(unittest.TestCase):
    def test_deduplicate_listings_merges_similar_titles(self) -> None:
        listings = [
            UnifiedListing("airbnb", "1", "Sakura Apartment Osaka", 15000, 4.7, 10, 6, "apartment", None, None, "a"),
            UnifiedListing("booking", "2", "Sakura Apartment Osaka", 16000, 4.8, 12, 6, "apartment", None, None, "b"),
        ]
        deduped = deduplicate_listings(listings)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].price, 15000)

    def test_classify_ring_core(self) -> None:
        target = PricingInput("Osaka", "2026-05-10", "2026-05-13", 6, "apartment", 12000)
        listing = UnifiedListing("airbnb", "1", "Apt", 13000, 4.8, 20, 6, "apartment", None, None, "url", distance_km=0.4)
        self.assertEqual(classify_ring(listing, target), "core")

    def test_compute_market_metrics(self) -> None:
        listings = [
            UnifiedListing("airbnb", "1", "A", 12000, None, None, 6, "apartment", None, None, None, ring="core"),
            UnifiedListing("booking", "2", "B", 14000, None, None, 6, "hotel", None, None, None, ring="functional"),
            UnifiedListing("agoda", "3", "C", 9000, None, None, 5, "apartment", None, None, None, ring="market"),
        ]
        metrics = compute_market_metrics(listings)
        self.assertEqual(metrics.core_count, 1)
        self.assertEqual(metrics.market_floor, 9000)
        self.assertIn("airbnb", metrics.ota_breakdown)

    def test_compute_pricing_decision_uses_functional_when_core_thin(self) -> None:
        target = PricingInput("Osaka", "2099-05-10", "2099-05-13", 6, "apartment", 12000)
        metrics = MarketMetrics(
            core_count=2,
            functional_count=6,
            market_count=10,
            priced_core_count=1,
            priced_functional_count=4,
            priced_market_count=6,
            priced_total_count=8,
            core_median=14000,
            functional_median=15000,
            market_floor=8000,
            market_ceiling=22000,
            ota_breakdown={},
        )
        trend = GoogleTrendSignal(72, "up", ["Osaka hotel"])
        decision = compute_pricing_decision(target=target, metrics=metrics, google_trend=trend)
        self.assertEqual(decision.confidence, "medium")
        self.assertGreater(decision.suggested_price, 15000)
        self.assertIn(decision.booking_velocity, {"steady", "slow", "fast"})

    def test_build_line_report_contains_market_snapshot(self) -> None:
        target = PricingInput("Osaka", "2099-05-10", "2099-05-13", 6, "apartment", 12000)
        metrics = MarketMetrics(
            core_count=3,
            functional_count=8,
            market_count=20,
            priced_core_count=2,
            priced_functional_count=5,
            priced_market_count=7,
            priced_total_count=9,
            core_median=14000,
            functional_median=15000,
            market_floor=8000,
            market_ceiling=22000,
            ota_breakdown={"airbnb": {"avg_price": 15000, "listing_count": 5, "priced_listing_count": 3}},
        )
        trend = GoogleTrendSignal(65, "up", ["Osaka hotel"])
        decision = PricingDecision(16500, "medium", [15000, 18000], "Fallback to functional comps.", 16500, "medium", "steady")
        report = build_line_report(target=target, metrics=metrics, trend=trend, decision=decision)
        self.assertIn("Market Snapshot (6 Guests)", report)
        self.assertIn("Airbnb avg: ¥15,000", report)
        self.assertIn("Priced listings usable: 9", report)
        self.assertIn("Vacancy pressure:", report)

    def test_needs_detail_enrichment_detects_missing_fields(self) -> None:
        listing = UnifiedListing("airbnb", "1", "A", None, None, None, None, None, None, None, "url")
        self.assertTrue(needs_detail_enrichment(listing))

    def test_detail_priority_prefers_missing_price(self) -> None:
        target = PricingInput("Osaka", "2026-05-10", "2026-05-13", 6, "apartment", 12000)
        missing_price = UnifiedListing("airbnb", "1", "Sakura Osaka", None, None, None, 6, "apartment", None, None, "url")
        has_price = UnifiedListing("airbnb", "2", "Sakura Osaka", 15000, None, None, 6, "apartment", None, None, "url")
        self.assertLess(detail_priority(missing_price, target), detail_priority(has_price, target))

    def test_geocode_query_prefers_location_then_title_hint(self) -> None:
        with_location = UnifiedListing("airbnb", "1", "Anything", None, None, None, None, None, None, None, None, location="Naniwa-ku, Osaka")
        self.assertEqual(geocode_query_for_record(with_location), "Naniwa-ku, Osaka")

        from_title = UnifiedListing("airbnb", "2", "Apartment in Naniwa Ward Osaka", None, None, None, None, None, None, None, None)
        self.assertEqual(geocode_query_for_record(from_title), "Naniwa Ward Osaka")

    def test_vacancy_pressure_can_discount_price(self) -> None:
        target = PricingInput(
            "2099-Osaka",
            "2099-05-10",
            "2099-05-13",
            6,
            "apartment",
            12000,
            total_units=10,
            empty_units=8,
            recent_bookings_7d=0,
        )
        metrics = MarketMetrics(
            core_count=0,
            functional_count=0,
            market_count=5,
            priced_core_count=0,
            priced_functional_count=0,
            priced_market_count=2,
            priced_total_count=2,
            core_median=None,
            functional_median=None,
            market_floor=10000,
            market_ceiling=16000,
            ota_breakdown={},
        )
        trend = GoogleTrendSignal(0, "stable", ["Osaka hotel"])
        decision = compute_pricing_decision(target=target, metrics=metrics, google_trend=trend)
        self.assertEqual(decision.vacancy_pressure, "high")
        self.assertEqual(decision.booking_velocity, "slow")
        self.assertLess(decision.suggested_price, 11000)

    def test_low_confidence_does_not_get_fast_velocity_premium(self) -> None:
        target = PricingInput(
            "2099-Osaka",
            "2099-05-10",
            "2099-05-13",
            6,
            "apartment",
            12000,
            total_units=10,
            empty_units=0,
            recent_bookings_7d=5,
        )
        metrics = MarketMetrics(
            core_count=0,
            functional_count=0,
            market_count=2,
            priced_core_count=0,
            priced_functional_count=0,
            priced_market_count=2,
            priced_total_count=2,
            core_median=None,
            functional_median=None,
            market_floor=10000,
            market_ceiling=16000,
            ota_breakdown={},
        )
        trend = GoogleTrendSignal(0, "stable", ["Osaka hotel"])
        decision = compute_pricing_decision(target=target, metrics=metrics, google_trend=trend)
        self.assertEqual(decision.confidence, "low")
        self.assertEqual(decision.booking_velocity, "fast")
        self.assertEqual(decision.suggested_price, 11000)

    def test_normalize_listing_url_for_airbnb_relative_path(self) -> None:
        self.assertEqual(
            normalize_listing_url("airbnb", "/rooms/12345"),
            "https://www.airbnb.com/rooms/12345",
        )

    def test_deduplicate_keeps_generic_airbnb_titles_when_urls_differ(self) -> None:
        listings = [
            UnifiedListing("airbnb", "id1", "airbnb listing 1 abc", None, None, None, None, None, None, None, "https://www.airbnb.com/rooms/111"),
            UnifiedListing("airbnb", "id2", "airbnb listing 1 def", None, None, None, None, None, None, None, "https://www.airbnb.com/rooms/222"),
        ]
        deduped = deduplicate_listings(listings)
        self.assertEqual(len(deduped), 2)

    def test_airbnb_specific_detail_parsers(self) -> None:
        text = "Entire rental unit hosted by Aki 6 guests 4.91 83 reviews ¥27,000 total"
        self.assertEqual(infer_airbnb_property_type(text), "apartment")
        self.assertEqual(infer_airbnb_reviews(text), 83)
        self.assertEqual(infer_airbnb_rating(text), 4.91)
        self.assertEqual(infer_airbnb_nightly_price(text, nights=3), 9000.0)

    def test_airbnb_multi_night_price_uses_current_total(self) -> None:
        text = "Guest favorite Apartment in Osaka ¥ 78,539 ¥ 68,927 Show price breakdown for 3 nights"
        self.assertEqual(infer_airbnb_nightly_price(text, nights=3), 22975.67)


if __name__ == "__main__":
    unittest.main()
