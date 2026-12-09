"""경로 제공 서비스의 결과를 최적화기 입력과 구간 운임으로 정리한다."""

from unicodedata import normalize

from app.crawling.google_maps import GoogleMapsRouteInputError

WALK = "도보"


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
