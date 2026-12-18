"""근처 역 조회 → 경로 수집 → 방문 순서 최적화 → 좌표 보완 → 응답 조립."""

import asyncio
import logging
from contextlib import AsyncExitStack
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from functools import partial
from typing import cast
from zoneinfo import ZoneInfo

from app.clients.heartrails import get_nearest_stations, get_stations
from app.errors import ProviderResponseError, RouteDataError
from app.optimizer import optimize_visit_orders
from app.optimizer.types import Plan, Quote, RoutePoint, RouteResult, StationPair
from app.schemas.route import (
    DayInput,
    Leg,
    Location,
    OptimizedDay,
    RouteRequest,
    RouteResponse,
    Station,
    TransportStep,
    Visit,
)
from app.services.route_fares import RouteSearch

JAPAN_TIMEZONE = ZoneInfo("Asia/Tokyo")
logger = logging.getLogger(__name__)


def find_stations(day: DayInput) -> dict[str, Station]:
    """1. 관광지마다 가장 가까운 역 하나를 연결한다. 방문 ID는 역과 별개다."""
    stations: dict[str, Station] = {}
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
    by_name: dict[str, Station] = {}
    for station in stations.values():
        if station.name in by_name and station != by_name[station.name]:
            raise RouteDataError(
                f"{station.name}: 동명이역 구분이 필요합니다. 크롤러 입력 확장 TODO"
            )
        by_name[station.name] = station
    return stations


async def collect_quotes(
    stations: dict[str, Station],
    search: RouteSearch,
    route_stations: dict[tuple[str, str], Station],
) -> list[Quote]:
    """2. 필요한 경우 페이지 하나를 열어 모든 방향의 역 간 후보를 조회한다."""
    quotes: list[Quote] = []
    cache: dict[tuple[str, str], RouteResult] = {}
    known = {station.name: station for station in stations.values()}
    check_google = partial(
        cache_route_stations, known_stations=known, route_stations=route_stations
    )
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
                    result = await search.route(key, check_google=check_google)
                    if result is None:
                        raise RouteDataError(
                            f"{key[0]} → {key[1]}: 이동 경로가 없습니다."
                        )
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


def find_route_station(
    name: str,
    line: str,
    known_stations: dict[str, Station],
    route_stations: dict[tuple[str, str], Station],
) -> Station:
    key = name, line
    if key not in route_stations:
        if name in known_stations:
            route_stations[key] = known_stations[name]
        else:
            logger.info("환승역 좌표 조회: %s (%s)", name, line)
            results = get_stations(name, line=line)
            if not results:
                raise ProviderResponseError(
                    f"{name} ({line}): HeartRails에서 역 좌표를 찾을 수 없습니다."
                )
            raw = results[0]
            route_stations[key] = Station(
                name=raw["name"],
                location=Location(lat=raw["latitude"], lng=raw["longitude"]),
                prefecture=raw.get("prefecture"),
            )
    return route_stations[key]


def cache_route_stations(
    route: list[RoutePoint],
    known_stations: dict[str, Station],
    route_stations: dict[tuple[str, str], Station],
) -> None:
    for origin, destination in zip(route, route[1:]):
        line = cast(str, origin["line"])
        for name in (origin["station"], destination["station"]):
            find_route_station(name, line, known_stations, route_stations)


def find_route_stations(
    stations: dict[str, Station],
    plan: Plan,
    route_stations: dict[tuple[str, str], Station],
) -> None:
    """4. HeartRails의 역 이름·좌표를 준비한다. 관광지 근처 역은 재사용한다."""
    known_stations = {station.name: station for station in stations.values()}
    for quote in plan["legs"]:
        # collect_quotes()에서 채운 역 정보는 최적화 이후에도 유지된다.
        pair = cast(StationPair, quote.get("stations"))
        if pair["from"] == pair["to"]:
            continue
        cache_route_stations(quote["result"]["route"], known_stations, route_stations)


def build_day_output(
    day: DayInput,
    day_date: date,
    start_at: datetime,
    stations: dict[str, Station],
    plan: Plan,
    route_stations: dict[tuple[str, str], Station],
) -> OptimizedDay:
    """5. 준비된 좌표와 최적 순서로 방문·이동 일시와 요금 응답을 조립한다."""
    places = {
        f"day-{day.dayIndex}-place-{index}": place
        for index, place in enumerate(day.places, start=1)
    }
    visits: list[Visit] = []
    legs: list[Leg] = []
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
        try:
            arrival_at = current + timedelta(minutes=result["time"])
        except OverflowError as exc:
            raise RouteDataError(
                f"{day.dayIndex}일차: 이동 시간을 더한 도착 일시가 지원하는 날짜 범위를 초과했습니다."
            ) from exc
        route: list[TransportStep] = []
        pair = cast(StationPair, quote.get("stations"))
        if pair["from"] != pair["to"]:
            for origin, destination in zip(result["route"], result["route"][1:]):
                line = cast(str, origin["line"])
                route.append(
                    TransportStep(
                        fromStation=route_stations[origin["station"], line],
                        toStation=route_stations[destination["station"], line],
                        line=line,
                        fare=origin.get("fare"),
                    )
                )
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


async def optimize_route(request: RouteRequest) -> RouteResponse:
    """근처 역 → 경로 수집 → 최적화 → 좌표 보완 → 응답. 일차별로 독립 실행한다."""
    if request.includeAccessWalking:
        from app.services.access_route_service import optimize_with_access

        return await optimize_with_access(request)
    days: list[OptimizedDay] = []
    for day in sorted(request.days, key=lambda item: item.dayIndex):
        day_date = request.startDate + timedelta(days=day.dayIndex - 1)
        start_at = datetime.combine(
            day_date, time.fromisoformat(day.dailyStartTime), tzinfo=JAPAN_TIMEZONE
        )
        logger.info("%s일차: 근처 역 조회", day.dayIndex)
        # 1. 관광지마다 가장 가까운 역 하나를 연결한다. 방문 ID는 역과 별개다.
        stations = await asyncio.to_thread(find_stations, day)
        route_stations: dict[tuple[str, str], Station] = {}
        async with AsyncExitStack() as stack:
            search = RouteSearch(start_at, stack)
            quotes = await collect_quotes(stations, search, route_stations)
            plan: Plan
            if len(stations) == 1:
                plan = {"order": list(stations), "legs": [], "time": 0, "fee": 0}
            else:
                plan = optimize_visit_orders(list(stations), quotes, limit=1)[0]
            await asyncio.to_thread(find_route_stations, stations, plan, route_stations)
            for quote in plan["legs"]:
                pair = cast(StationPair, quote["stations"])
                await search.fill_fares((pair["from"], pair["to"]), quote["result"])
        days.append(
            build_day_output(day, day_date, start_at, stations, plan, route_stations)
        )

    return RouteResponse(
        startDate=request.startDate,
        dayCount=request.dayCount,
        days=days,
        totalTravelMinutes=sum(day.totalTravelMinutes for day in days),
        totalTransportFare=sum(day.totalTransportFare for day in days),
    )
