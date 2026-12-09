"""근처 역 조회 → 경로 수집 → 방문 순서 최적화 → 환승역 좌표 보완."""

import asyncio
import logging
import os
from copy import deepcopy
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import ValidationError
from requests import RequestException
from requests import Timeout as RequestsTimeout

from app.clients.heartrails import get_nearest_stations, get_stations
from app.crawling import crawl_route
from app.crawling.google_maps import GoogleMapsAccessError, crawl_google_route
from app.errors import ProviderError
from app.optimizer import optimize_visit_order, quotes_from_segments
from app.optimizer.optimizer import validate_quote
from app.schemas.route import (
    Leg,
    Location,
    OptimizedDay,
    RouteRequest,
    RouteResponse,
    Station,
    TransportStep,
    Visit,
)
from app.services.route_fares import (
    direct_fare,
    fill_segment_fares,
    google_result,
)

JAPAN_TIMEZONE = ZoneInfo("Asia/Tokyo")
logger = logging.getLogger(__name__)


class RouteDataError(ValueError):
    """입력한 여행지로 유효한 동선을 만들 수 없다."""


class RouteProviderError(RuntimeError):
    """외부 역·경로 정보 제공 서비스 조회에 실패했다."""


class RouteProviderTimeout(RouteProviderError):
    """외부 역·경로 정보 제공 서비스의 응답 시간이 초과됐다."""


def find_stations(day):
    """1. 관광지마다 가장 가까운 역 하나를 연결한다. 방문 ID는 역과 별개다."""
    stations = {}
    for index, place in enumerate(day.places, start=1):
        visit_id = f"day-{day.dayIndex}-place-{index}"
        results = get_nearest_stations(place.location.lat, place.location.lng, limit=1)
        if not results:
            raise RouteDataError(
                f"{day.dayIndex}일차 {place.name}: 근처 역이 없습니다."
            )
        raw = results[0]
        stations[visit_id] = Station(
            name=raw["name"],
            location=Location(lat=raw["latitude"], lng=raw["longitude"]),
            prefecture=raw.get("prefecture"),
        )

    # 크롤러가 역 이름만 받으므로, 동명이역을 같은 역으로 취급하지 않는다.
    by_name = {}
    for station in stations.values():
        if station.name in by_name and station != by_name[station.name]:
            raise RouteDataError(
                f"{station.name}: 동명이역 구분이 필요합니다. 크롤러 입력 확장 TODO"
            )
        by_name[station.name] = station
    return stations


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
    def __init__(self, start_at):
        self.start_at = start_at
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
            try:
                result = await crawl_route(
                    *key, departure_time=self.start_at, headless=self.headless
                )
            except RuntimeError as exc:
                raise RouteProviderError("Ekispert 경로 조회에 실패했습니다.") from exc
            self.ekispert_cache[key] = result["routes"]
        return self.ekispert_cache[key]

    async def route(self, key):
        result = await self.google(key)
        if result is not None:
            return result
        routes = await self.ekispert(key)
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
        except (RouteProviderError, PlaywrightError, TimeoutError) as exc:
            logger.info("Ekispert 구간 운임 조회 실패 %s → %s: %s", *key, exc)
            return None

    async def fill_fares(self, quote):
        result = quote["result"]
        key = quote["stations"]["from"], quote["stations"]["to"]
        if key[0] == key[1]:
            return
        google_first = self.google_cache.get(key) is not None

        async def search_direct(start, end, line):
            return await self.direct(start, end, line, google_first=google_first)

        await fill_segment_fares(
            result, search_direct, self.fares.setdefault(google_first, {})
        )


async def collect_quotes(stations, start_at, search, transfer_stations):
    """2. 모든 방향의 역 간 후보를 조회하고 구간마다 가장 빠른 후보를 고른다."""
    quotes, cache = [], {}
    by_name = {station.name: station for station in stations.values()}
    for from_id, departure in stations.items():
        for to_id, arrival in stations.items():
            if from_id == to_id:
                continue
            key = departure.name, arrival.name
            if key not in cache:
                if departure.name == arrival.name:
                    # 서로 다른 관광지라도 같은 역이면 역 간 비용만 0이다.
                    # TODO: 실제 관광지 사이 도보 경로/시간은 별도 조회해야 한다.
                    cache[key] = {
                        "time": 0,
                        "fee": 0,
                        "route": [
                            {"station": departure.name, "line": "동일 역"},
                            {"station": arrival.name, "line": None},
                        ],
                    }
                else:
                    logger.info("경로 조회: %s → %s (%s)", *key, start_at.isoformat())
                    result = await search.route(key)
                    try:
                        if search.google_cache.get(key) is not None:
                            await asyncio.to_thread(
                                route_steps, result["route"], by_name, transfer_stations
                            )
                    except RouteDataError:
                        logger.info("Google Maps 환승역 좌표 조회 실패 %s → %s", *key)
                        search.google_cache[key] = None
                        result = await search.route(key)
                    cache[key] = result
            quotes.append(
                {
                    "from": from_id,
                    "to": to_id,
                    "stations": {"from": departure.name, "to": arrival.name},
                    "source": "snapshot",
                    "result": deepcopy(cache[key]),
                }
            )
    return quotes


def find_route_station(name, line, known_stations, cache):
    """관광지 근처 역을 재사용하고, 환승역은 노선 → 역명 순으로 조회한다."""
    if name in known_stations:
        return known_stations[name]
    key = name, line
    if key not in cache:
        logger.info("환승역 좌표 조회: %s (%s)", name, line)
        results = get_stations(name, line=line)
        if not results:
            raise RouteDataError(
                f"{name} ({line}): HeartRails에서 역 좌표를 찾을 수 없습니다."
            )
        raw = results[0]
        cache[key] = Station(
            name=name,
            location=Location(lat=raw["latitude"], lng=raw["longitude"]),
            prefecture=raw.get("prefecture"),
        )
    return cache[key]


def route_steps(points, stations, cache):
    return [
        TransportStep(
            fromStation=find_route_station(
                origin["station"], origin["line"], stations, cache
            ),
            toStation=find_route_station(
                destination["station"], origin["line"], stations, cache
            ),
            line=origin["line"],
            fare=origin.get("fare"),
        )
        for origin, destination in zip(points, points[1:])
    ]


def build_day_output(day, day_date, start_at, stations, plan, transfer_stations):
    """4. 최적 순서에 원래 관광지 정보를 붙이고 이동 기준 일시/요금을 정리한다."""
    places = {
        f"day-{day.dayIndex}-place-{index}": place
        for index, place in enumerate(day.places, start=1)
    }
    station_by_name = {station.name: station for station in stations.values()}
    visits, legs = [], []
    current = start_at
    for order, visit_id in enumerate(plan["order"], start=1):
        place = places[visit_id]
        visits.append(
            Visit(
                visitId=visit_id,
                order=order,
                name=place.name,
                location=place.location,
                googlePlaceId=place.googlePlaceId,
                station=stations[visit_id],
                estimatedArrivalAt=current,
                estimatedDepartureAt=current if order < len(plan["order"]) else None,
            )
        )
        if order == len(plan["order"]):
            break
        quote = plan["legs"][order - 1]
        result = quote["result"]
        arrival_at = current + timedelta(minutes=result["time"])
        route = []
        if quote["stations"]["from"] != quote["stations"]["to"]:
            route = route_steps(result["route"], station_by_name, transfer_stations)
        legs.append(
            Leg(
                fromVisitId=quote["from"],
                toVisitId=quote["to"],
                departureAt=current,
                arrivalAt=arrival_at,
                durationMinutes=result["time"],
                fare=result["fee"],
                route=route,
            )
        )
        current = arrival_at
    return OptimizedDay(
        dayIndex=day.dayIndex,
        date=day_date,
        startAt=start_at,
        endAt=current,
        visits=visits,
        legs=legs,
        totalTravelMinutes=plan["time"],
        totalTransportFare=plan["fee"],
    )


async def _optimize_route(request: RouteRequest) -> RouteResponse:
    """입력 검증 → 근처 역 → 경로 수집 → 최적화 → 응답. 일차별로 독립 실행한다."""
    days = []
    for day in sorted(request.days, key=lambda item: item.dayIndex):
        day_date = request.startDate + timedelta(days=day.dayIndex - 1)
        start_at = datetime.combine(
            day_date, time.fromisoformat(day.dailyStartTime), tzinfo=JAPAN_TIMEZONE
        )
        logger.info("%s일차: 근처 역 조회", day.dayIndex)
        stations = await asyncio.to_thread(find_stations, day)
        search = RouteSearch(start_at)
        transfer_stations = {}
        quotes = await collect_quotes(stations, start_at, search, transfer_stations)

        # 3. 역 이름이 아닌 장소 ID를 최적화하므로 같은 역의 관광지도 유지된다.
        if len(stations) == 1:
            plan = {"order": list(stations), "legs": [], "time": 0, "fee": 0}
        else:
            try:
                plan = optimize_visit_order(list(stations), quotes)
            except ValueError as exc:
                raise RouteDataError(
                    "입력한 관광지의 동선을 계산할 수 없습니다."
                ) from exc
        for quote in plan["legs"]:
            await search.fill_fares(quote)
        days.append(
            await asyncio.to_thread(
                build_day_output,
                day,
                day_date,
                start_at,
                stations,
                plan,
                transfer_stations,
            )
        )

    return RouteResponse(
        startDate=request.startDate,
        dayCount=request.dayCount,
        days=days,
        totalTravelMinutes=sum(day.totalTravelMinutes for day in days),
        totalTransportFare=sum(day.totalTransportFare for day in days),
    )


async def optimize_route(request: RouteRequest) -> RouteResponse:
    """외부 조회 오류를 호출자가 HTTP 상태로 변환할 수 있는 예외로 정리한다."""
    try:
        return await _optimize_route(request)
    except (RequestsTimeout, PlaywrightTimeoutError) as exc:
        raise RouteProviderTimeout(
            "외부 역·경로 정보 조회 시간이 초과되었습니다."
        ) from exc
    except (RequestException, PlaywrightError) as exc:
        raise RouteProviderError("외부 역·경로 정보 조회에 실패했습니다.") from exc
    except (ValidationError, KeyError, TypeError) as exc:
        raise RouteProviderError(
            "외부 역·경로 정보의 응답 형식이 올바르지 않습니다."
        ) from exc
