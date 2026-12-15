"""경로 제공 서비스의 결과를 최적화기 입력과 구간 운임으로 정리한다."""

import asyncio
import logging
import os
from contextlib import AsyncExitStack
from unicodedata import normalize

from playwright.async_api import Error as PlaywrightError

from app.crawling import browser_page, crawl_route
from app.crawling.google_maps import (
    GoogleMapsAccessError,
    GoogleMapsRouteInputError,
    crawl_google_route,
)
from app.errors import ProviderError, ProviderResponseError, RouteDataError
from app.optimizer import quotes_from_segments
from app.optimizer.optimizer import validate_quote

WALK = "도보"
logger = logging.getLogger(__name__)


def station_name(value: str) -> str:
    return normalize("NFKC", value).strip().removesuffix("駅")


def line_name(value: str) -> str:
    return "".join(normalize("NFKC", value).split())


def google_result(data: dict, departure: str, arrival: str) -> dict:
    """Google의 전체 운임과 노선별 운임을 별도로 보존한다."""
    summary = data["summary"]
    total = summary["fare"]
    transit = [segment for segment in data["segments"] if segment["mode"] != "walk"]
    if not transit or not total or total["currency"] != "JPY":
        raise GoogleMapsRouteInputError("Google Maps 전체 운임을 확인할 수 없습니다.")
    if station_name(transit[0]["from"]["name"]) != station_name(
        departure
    ) or station_name(transit[-1]["to"]["name"]) != station_name(arrival):
        raise GoogleMapsRouteInputError("Google Maps 승하차 역이 요청한 역과 다릅니다.")

    points = []
    for segment in data["segments"]:
        start = station_name(segment["from"]["name"])
        end = station_name(segment["to"]["name"])
        if segment["mode"] == "walk" and start == end:
            continue
        line = WALK if segment["mode"] == "walk" else segment["line"]
        if not line:
            raise GoogleMapsRouteInputError("Google Maps 노선을 확인할 수 없습니다.")
        if points and points[-1]["end"] != start:
            raise GoogleMapsRouteInputError(
                "Google Maps 이동 구간이 연결되지 않습니다."
            )
        points.append(
            {"station": start, "end": end, "line": line, "fare": segment["fare"]}
        )
    if points[0]["station"] != station_name(departure) or points[-1][
        "end"
    ] != station_name(arrival):
        raise GoogleMapsRouteInputError(
            "Google Maps 경로의 양 끝이 요청한 역과 다릅니다."
        )
    if len(transit) == 1:
        next(point for point in points if point["line"] != WALK)["fare"] = total[
            "amount"
        ]
    route = [
        {"station": point["station"], "line": point["line"], "fare": point["fare"]}
        for point in points
    ]
    route[0]["station"] = departure
    route.append({"station": arrival, "line": None})
    return {"time": summary["durationMinutes"], "fee": total["amount"], "route": route}


def direct_fare(candidates, start: str, end: str, line: str) -> int | None:
    """동일 방향, 동일 노선, 직통이며 운임이 일치하는 후보만 사용한다."""
    fares = set()
    for result in candidates:
        route = result["route"]
        fee = result["fee"]
        if (
            len(route) == 2
            and station_name(route[0]["station"]) == station_name(start)
            and station_name(route[1]["station"]) == station_name(end)
            and route[0]["line"]
            and line_name(route[0]["line"]) == line_name(line)
            and type(fee) is int
            and fee >= 0
        ):
            fares.add(fee)
    return next(iter(fares)) if len(fares) == 1 else None


async def fill_segment_fares(result, search_direct, cache) -> None:
    route = result["route"]
    for start, end in zip(route, route[1:]):
        line = start["line"]
        if line == WALK:
            start["fare"] = 0
        elif len(route) == 2:
            start["fare"] = result["fee"]
        elif start.get("fare") is None:
            key = start["station"], end["station"], line
            if key not in cache:
                cache[key] = await search_direct(*key)
            start["fare"] = cache[key]


def select_route(key, routes):
    valid = []
    for result in routes:
        try:
            validate_quote({"from": key[0], "to": key[1], "result": result})
        except ValueError:
            continue
        valid.append(result)
    selected, _ = quotes_from_segments(
        [{"departure": key[0], "arrival": key[1], "routes": valid}],
        selection="fastest",
    )
    return selected[0]["result"]


class RouteSearch:
    def __init__(self, start_at, browser_stack):
        self.start_at = start_at
        self.ekispert_resources = AsyncExitStack()
        browser_stack.push_async_callback(self.ekispert_resources.aclose)
        self.ekispert_page = None
        self.headless = os.getenv("JPASS_CRAWLER_HEADLESS", "false").lower() in {
            "1",
            "true",
            "yes",
        }
        self.google_limited = False
        self.google_cache = {}
        self.ekispert_cache = {}
        self.fares = {}

    async def google(self, key, *, line=None):
        cache_key = (*key, line) if line else key
        if cache_key not in self.google_cache:
            self.google_cache[cache_key] = None
            if not self.google_limited:
                try:
                    async with asyncio.timeout(25):
                        data = await crawl_google_route(
                            *key,
                            departure_time=self.start_at,
                            headless=self.headless,
                            line=line,
                        )
                    self.google_cache[cache_key] = select_route(
                        key, [google_result(data, *key)]
                    )
                except (
                    ProviderError,
                    PlaywrightError,
                    TimeoutError,
                    ValueError,
                ) as exc:
                    self.google_limited = isinstance(exc, GoogleMapsAccessError)
                    logger.info("Google Maps 조회 실패 %s → %s: %s", *key, exc)
        return self.google_cache[cache_key]

    async def ekispert(self, key):
        if key not in self.ekispert_cache:
            if self.ekispert_page is None:
                self.ekispert_page = await self.ekispert_resources.enter_async_context(
                    browser_page(headless=self.headless)
                )
            result = await crawl_route(
                self.ekispert_page, *key, departure_time=self.start_at
            )
            if not isinstance(result, dict) or not isinstance(
                result.get("routes"), list
            ):
                raise ProviderResponseError(
                    "Ekispert 경로 응답 형식이 올바르지 않습니다."
                )
            self.ekispert_cache[key] = result["routes"]
        return self.ekispert_cache[key]

    async def route(self, key, *, check_google=None):
        result = await self.google(key)
        if result is not None and check_google is not None:
            try:
                await asyncio.to_thread(check_google, result["route"])
            except ProviderResponseError as exc:
                logger.info("Google Maps 환승역 좌표 조회 실패 %s → %s: %s", *key, exc)
                self.google_cache[key] = result = None
        if result is not None:
            return result
        routes = await self.ekispert(key)
        if not routes:
            return None
        try:
            return select_route(key, routes)
        except ValueError as exc:
            raise RouteDataError(
                f"{key[0]} → {key[1]}: 유효한 이동 경로가 없습니다."
            ) from exc

    async def direct(self, start, end, line, *, google_first):
        key = start, end
        if google_first:
            # 역명 또는 노선을 함께 검색하면 선택되는 승강장과 추천 경로가 달라질 수 있다.
            search_lines = (None, line) if key in self.google_cache else (line, None)
            for search_line in search_lines:
                route = await self.google(key, line=search_line)
                if route is not None:
                    fare = direct_fare([route], start, end, line)
                    if fare is not None:
                        return fare
        try:
            async with asyncio.timeout(25):
                return direct_fare(await self.ekispert(key), start, end, line)
        except (ProviderError, PlaywrightError, TimeoutError) as exc:
            if isinstance(exc, TimeoutError):
                self.ekispert_page = None
                await self.ekispert_resources.aclose()
            logger.info("Ekispert 구간 운임 조회 실패 %s → %s: %s", *key, exc)
            return None

    async def fill_fares(self, key, result):
        if key[0] == key[1]:
            return
        google_first = self.google_cache.get(key) is not None

        async def search_direct(start, end, line):
            return await self.direct(start, end, line, google_first=google_first)

        await fill_segment_fares(
            result, search_direct, self.fares.setdefault(google_first, {})
        )
