import unittest

from airbnb_competitor_scraper import (
    ListingRecord,
    build_line_message,
    build_pricing_recommendation,
    infer_guest_capacity,
    infer_price_from_text,
    infer_property_type,
    match_score,
)


class PricingPipelineTests(unittest.TestCase):
    def test_match_score_prefers_exact_capacity(self) -> None:
        listing = ListingRecord(
            listing_id="1",
            title="A",
            url="https://example.com",
            price_per_night=18000,
            total_price=None,
            rating=4.8,
            number_of_reviews=120,
            property_type="Entire apartment",
            guest_capacity=6,
            location="Osaka",
            superhost_status=True,
        )
        score, reason = match_score(listing, 6)
        self.assertEqual(score, 1.0)
        self.assertIn("exact capacity match", reason)

    def test_build_pricing_recommendation_uses_priced_comps(self) -> None:
        records = [
            ListingRecord(
                listing_id="1",
                title="Comp 1",
                url="https://example.com/1",
                price_per_night=18000,
                total_price=None,
                rating=4.8,
                number_of_reviews=120,
                property_type="Entire apartment",
                guest_capacity=6,
                location="Osaka",
                superhost_status=True,
            ),
            ListingRecord(
                listing_id="2",
                title="Comp 2",
                url="https://example.com/2",
                price_per_night=20000,
                total_price=None,
                rating=4.9,
                number_of_reviews=80,
                property_type="Entire apartment",
                guest_capacity=6,
                location="Osaka",
                superhost_status=False,
            ),
        ]
        recommendation = build_pricing_recommendation(records, target_capacity=6, nights=3, top_n=2)
        self.assertEqual(recommendation.median_price, 19000.0)
        self.assertEqual(recommendation.comparable_count, 2)
        self.assertEqual(recommendation.priced_listing_count, 2)
        self.assertEqual(recommendation.confidence_label, "low")
        self.assertEqual(len(recommendation.top_competitors), 2)

    def test_line_message_contains_recommendation_summary(self) -> None:
        recommendation = build_pricing_recommendation(
            [
                ListingRecord(
                    listing_id="1",
                    title="Comp 1",
                    url="https://example.com/1",
                    price_per_night=18000,
                    total_price=None,
                    rating=4.8,
                    number_of_reviews=120,
                    property_type="Entire apartment",
                    guest_capacity=6,
                    location="Osaka",
                    superhost_status=True,
                )
            ],
            target_capacity=6,
            nights=3,
            top_n=1,
        )
        message = build_line_message(
            location="Osaka",
            checkin_date="2026-05-10",
            checkout_date="2026-05-13",
            recommendations=[recommendation],
            top_items=1,
        )
        self.assertIn("Airbnb pricing digest", message)
        self.assertIn("6 guests", message)
        self.assertIn("Suggested:", message)
        self.assertIn("Confidence:", message)

    def test_infer_price_from_search_card_text(self) -> None:
        text = 'Apartment in Naniwa Ward ... ¥ 27,337 Show price breakdown for 3 nights ¥ 27,337'
        nightly, total = infer_price_from_text(text)
        self.assertEqual(total, 27337.0)
        self.assertEqual(nightly, round(27337.0 / 3, 2))

    def test_infer_capacity_and_property_type(self) -> None:
        text = "Home in Osaka maximum 16 people can stay"
        self.assertEqual(infer_guest_capacity(text), 16)
        self.assertEqual(infer_property_type("Apartment in Osaka"), "Apartment")


if __name__ == "__main__":
    unittest.main()
