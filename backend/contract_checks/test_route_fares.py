"""총 운임과 환승 구간별 운임의 API 계약."""

import unittest
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from http_fixture import controlled_browser_page

from app.crawling.google_maps import GoogleMapsAccessError
from app.crawling.google_maps_parser import extract_route
from app.errors import ProviderError
from app.schemas.route import RouteRequest
from app.services.route_fares import RouteSearch


def candidate(fee, *points):
    return {
        "time": 10,
        "fee": fee,
        "route": [{"station": name, "line": line} for name, line in points],
    }


def google_response(fee, *legs):
    return {
        "summary": {"fare": {"amount": fee, "currency": "JPY"}, "durationMinutes": 20},
        "segments": [
            {
                "from": {"name": start},
                "to": {"name": end},
                "line": line,
                "mode": "train",
                "fare": amount,
            }
            for start, end, line, amount in legs
        ],
    }


class RouteFareContract(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = await self.enterAsyncContext(AsyncExitStack())
        self.enterContext(
            patch("app.services.route_fares.browser_page", controlled_browser_page)
        )
        self.search = RouteSearch(
            datetime(2026, 12, 21, 8, tzinfo=ZoneInfo("Asia/Tokyo")), stack
        )

    async def test_google_uses_displayed_and_direct_fares(self):
        crawl = AsyncMock(
            side_effect=[
                google_response(
                    350, ("A駅", "B駅", "Line 1", 180), ("B駅", "C駅", "Line 2", None)
                ),
                google_response(150, ("B駅", "C駅", "Different line", None)),
                google_response(220, ("B駅", "C駅", "Line 2", None)),
            ]
        )
        with (
            patch("app.services.route_fares.crawl_google_route", crawl),
            patch("app.services.route_fares.crawl_route") as ekispert,
        ):
            result = await self.search.route(("A", "C"))
            await self.search.fill_fares(("A", "C"), result)
        self.assertEqual(result["fee"], 350)
        self.assertEqual(
            [point.get("fare") for point in result["route"]], [180, 220, None]
        )
        self.assertEqual(
            [call.kwargs["line"] for call in crawl.await_args_list],
            [None, "Line 2", None],
        )
        ekispert.assert_not_called()

    async def test_ekispert_checks_direction_line_and_directness(self):
        journeys = {
            ("A", "C"): [candidate(350, ("A", "Line 1"), ("B", "Line 2"), ("C", None))],
            ("A", "B"): [
                candidate(110, ("A", "Wrong line"), ("B", None)),
                candidate(130, ("A", "Line 1"), ("X", "Line 1"), ("B", None)),
                candidate(180, ("A", "Line 1"), ("B", None)),
            ],
            ("B", "C"): [candidate(200, ("C", "Line 2"), ("B", None))],
        }

        async def crawl(_page, start, end, **_kwargs):
            return {"routes": journeys[start, end]}

        with (
            patch(
                "app.services.route_fares.crawl_google_route",
                side_effect=ProviderError,
            ),
            patch(
                "app.services.route_fares.crawl_route", side_effect=crawl
            ) as ekispert,
        ):
            result = await self.search.route(("A", "C"))
            await self.search.fill_fares(("A", "C"), result)
            await self.search.fill_fares(("A", "C"), result)
        self.assertEqual(result["fee"], 350)
        self.assertEqual(
            [point.get("fare") for point in result["route"]], [180, None, None]
        )
        self.assertEqual(ekispert.await_count, 3)

    async def test_access_restriction_uses_ekispert_for_remaining_pairs(self):
        async def crawl(_page, start, end, **_kwargs):
            return {"routes": [candidate(180, (start, "Line 1"), (end, None))]}

        with (
            patch(
                "app.services.route_fares.crawl_google_route",
                side_effect=GoogleMapsAccessError,
            ) as google,
            patch(
                "app.services.route_fares.crawl_route", side_effect=crawl
            ) as ekispert,
        ):
            await self.search.route(("A", "B"))
            await self.search.route(("B", "A"))
        self.assertEqual(google.await_count, 1)
        self.assertEqual(ekispert.await_count, 2)

    async def test_direct_lookup_timeout_resets_the_shared_ekispert_page(self):
        pages, closed = [], []

        @asynccontextmanager
        async def browser(**_kwargs):
            page = object()
            pages.append(page)
            try:
                yield page
            finally:
                closed.append(page)

        crawl = AsyncMock(
            side_effect=[
                TimeoutError,
                {"routes": [candidate(200, ("B", "Line 1"), ("C", None))]},
            ]
        )
        with (
            patch("app.services.route_fares.browser_page", browser),
            patch("app.services.route_fares.crawl_route", crawl),
        ):
            self.assertIsNone(
                await self.search.direct("A", "B", "Line 1", google_first=False)
            )
            self.assertEqual(closed, pages)
            self.assertEqual(
                await self.search.direct("B", "C", "Line 1", google_first=False), 200
            )
            self.assertEqual(len(pages), 2)

    def test_age_accepts_zero_and_rejects_non_integer(self):
        payload = {
            "startDate": "2026-12-21",
            "dayCount": 1,
            "days": [
                {
                    "dayIndex": 1,
                    "places": [
                        {
                            "name": "place",
                            "location": {"lat": 35, "lng": 139},
                            "googlePlaceId": "id",
                        }
                    ],
                }
            ],
        }
        self.assertIsNone(RouteRequest.model_validate(payload).travelerAge)
        self.assertEqual(
            RouteRequest.model_validate(payload | {"travelerAge": 0}).travelerAge, 0
        )
        for invalid in (True, "12", 12.5, -1, 121):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                RouteRequest.model_validate(payload | {"travelerAge": invalid})

    def test_google_parser_reads_journey_and_departure_leg_amounts_separately(self):
        html = """
            <h1>20 分</h1>
            <div>8:00<h2>A駅</h2></div>
            <div data-group-id="transit_group_0">
              <div>8:00<h2>A駅</h2></div>
              <div data-groupid="transit_group_0">
                <img alt="電車">Line 1 10 分 180円
              </div>
              <div>8:10<h2>B駅</h2></div>
            </div>
            <div data-group-id="transit_group_1">
              <div>8:10<h2>B駅</h2></div>
              <div data-groupid="transit_group_1">
                <img alt="電車">Line 2 10 分
              </div>
              <div>8:20<h2>C駅</h2></div>
            </div>
            <div>8:20<h2>C駅</h2></div>
            <div>料金: 350円</div>
        """
        result = extract_route(html)
        self.assertEqual(result["summary"]["fare"]["amount"], 350)
        self.assertEqual([step["fare"] for step in result["segments"]], [180, None])
