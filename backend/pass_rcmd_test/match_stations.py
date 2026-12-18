"""동선 응답의 역을 철도 CSV에 매칭하는 독립 실행 PoC. 외부 API는 호출하지 않는다."""

import argparse
import csv
import json
from collections import Counter, defaultdict
from math import asin, cos, isfinite, radians, sin, sqrt
from pathlib import Path
from unicodedata import normalize

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEFAULT_LINE_CSV = BACKEND_DIR / "railway/line20260618free.csv"
MAX_DISTANCE_METERS = 1000.0
EARTH_RADIUS_METERS = 6_371_008.8
OMITTED_STATION_FIELDS = {
    "station_name_k",
    "station_name_r",
    "pref_cd",
    "post",
    "open_ymd",
    "close_ymd",
    "e_status",
    "e_sort",
}


def normalize_name(name: str) -> str:
    return "".join(normalize("NFKC", name).split())


def validate_coordinates(lat: float, lng: float) -> None:
    if (
        isinstance(lat, bool)
        or isinstance(lng, bool)
        or not isinstance(lat, (int, float))
        or not isinstance(lng, (int, float))
        or not isfinite(lat)
        or not isfinite(lng)
        or not -90 <= lat <= 90
        or not -180 <= lng <= 180
    ):
        raise ValueError(f"올바르지 않은 위도·경도: {lat!r}, {lng!r}")


def distance_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Haversine 공식으로 두 좌표 사이의 거리를 미터 단위로 계산한다."""
    delta_lat, delta_lng = radians(lat2 - lat1), radians(lng2 - lng1)
    value = (
        sin(delta_lat / 2) ** 2
        + cos(radians(lat1)) * cos(radians(lat2)) * sin(delta_lng / 2) ** 2
    )
    return 2 * EARTH_RADIUS_METERS * asin(sqrt(min(1.0, max(0.0, value))))


class StationMatcher:
    def __init__(self, csv_path: Path, line_csv_path: Path = DEFAULT_LINE_CSV):
        with line_csv_path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            if not {"line_cd", "line_name"}.issubset(reader.fieldnames or []):
                raise ValueError("노선 CSV에 line_cd 또는 line_name 컬럼이 없습니다.")
            line_names = {row["line_cd"]: row["line_name"] for row in reader}
        if not line_names:
            raise ValueError("노선 CSV가 비어 있습니다.")
        self.stations: list[dict] = []
        self.by_name: dict[str, list[dict]] = defaultdict(list)
        self.lines_by_station_group: dict[str, dict[str, str]] = defaultdict(dict)
        with csv_path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            required = {
                "station_cd",
                "station_g_cd",
                "station_name",
                "line_cd",
                "lat",
                "lon",
            }
            if not required.issubset(reader.fieldnames or []):
                raise ValueError("역 CSV에 필수 컬럼이 없습니다.")
            for row in reader:
                if row["line_cd"] not in line_names:
                    raise ValueError(
                        f"station_cd={row['station_cd']}: "
                        f"line_cd={row['line_cd']}를 노선 CSV에서 찾을 수 없습니다."
                    )
                record = {
                    key: value
                    for key, value in row.items()
                    if key not in OMITTED_STATION_FIELDS
                }
                # station_cd에 해당하는 역 행의 line_cd로 노선명을 연결한다.
                record.update(
                    line_name=line_names[row["line_cd"]],
                    lat=float(row["lat"]),
                    lon=float(row["lon"]),
                )
                validate_coordinates(record["lat"], record["lon"])
                self.stations.append(record)
                self.by_name[normalize_name(row["station_name"])].append(record)
                self.lines_by_station_group[row["station_g_cd"]][row["line_cd"]] = (
                    record["line_name"]
                )
        if not self.stations:
            raise ValueError("역 CSV가 비어 있습니다.")

    def common_lines(self, from_group: str | None, to_group: str | None) -> list[str]:
        if from_group is None or to_group is None:
            return []
        from_lines = self.lines_by_station_group[from_group]
        to_lines = self.lines_by_station_group[to_group]
        common_codes = from_lines.keys() & to_lines.keys()
        return [from_lines[code] for code in sorted(common_codes)]

    def match(self, station: dict) -> dict:
        name = station["name"]
        if not isinstance(name, str) or not normalize_name(name):
            raise ValueError("입력 역 이름은 비어 있지 않은 문자열이어야 합니다.")
        location = station["location"]
        lat, lng = location["lat"], location["lng"]
        validate_coordinates(lat, lng)
        name_matches = self.by_name.get(normalize_name(name), [])
        if len(name_matches) == 1:
            method = "name_unique"
            selected = name_matches[0]
        else:
            method = "name_nearest" if name_matches else "coordinate_nearest"
            selected = min(
                name_matches or self.stations,
                key=lambda row: (
                    distance_meters(lat, lng, row["lat"], row["lon"]),
                    row["station_cd"],
                ),
            )
        distance = distance_meters(lat, lng, selected["lat"], selected["lon"])
        # 이름이 단 한 행과 일치하면 성공. 좌표로 선택한 경우에만 1km를 검사한다.
        matched = method == "name_unique" or distance < MAX_DISTANCE_METERS
        record = selected if matched else {}
        metadata = {
            "status": "matched" if matched else "failed",
            "method": method,
            "nameMatchCount": len(name_matches),
            "distanceMeters": distance,
            "station_cd": record.get("station_cd"),
            "station_g_cd": record.get("station_g_cd"),
            "line_cd": record.get("line_cd"),
            "line": record.get("line_name"),
            "reason": None if matched else "distance_at_least_1000m",
        }
        if not matched:
            metadata["nearestStation"] = selected
        return metadata


def match_route_stations(route_output: dict, matcher: StationMatcher) -> dict:
    """패스 검색에 사용할 이동 구간의 출발역과 도착역에 매칭 정보를 추가한다."""
    matches: dict[str, dict] = {}
    statuses: Counter[str] = Counter()
    methods: Counter[str] = Counter()

    def enrich_station(station: dict) -> dict:
        key = json.dumps(station, sort_keys=True, ensure_ascii=False)
        if key not in matches:
            matches[key] = matcher.match(station)
        metadata = matches[key]
        statuses[metadata["status"]] += 1
        methods[metadata["method"]] += 1
        return {**station, "station_metadata": metadata}

    days = []
    for day in route_output["days"]:
        enriched_day = dict(day)
        enriched_day.pop("visits", None)
        enriched_day.pop("totalTravelMinutes", None)
        legs = []
        for leg in day["legs"]:
            enriched_leg = dict(leg)
            for field in ("fromVisitId", "toVisitId", "departureAt", "arrivalAt"):
                enriched_leg.pop(field, None)
            route = []
            for step in leg["route"]:
                from_station = enrich_station(step["fromStation"])
                to_station = enrich_station(step["toStation"])
                enriched_step = dict(step)
                enriched_step["boarded_line"] = enriched_step.pop("line")
                enriched_step["fromStation"] = from_station
                enriched_step["toStation"] = to_station
                enriched_step["line_candidates"] = matcher.common_lines(
                    from_station["station_metadata"]["station_g_cd"],
                    to_station["station_metadata"]["station_g_cd"],
                )
                route.append(enriched_step)
            enriched_leg["route"] = route
            legs.append(enriched_leg)
        enriched_day["legs"] = legs
        days.append(enriched_day)

    result = dict(route_output)
    result.pop("totalTravelMinutes", None)
    return {
        **result,
        "days": days,
        "maxDistanceMeters": MAX_DISTANCE_METERS,
        "summary": {
            "stationOccurrences": sum(statuses.values()),
            "uniqueInputStations": len(matches),
            "matched": statuses["matched"],
            "failed": statuses["failed"],
            "methods": dict(methods),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input", type=Path, default=BACKEND_DIR / "tests/route_flow_output.json"
    )
    parser.add_argument(
        "--stations",
        type=Path,
        default=BACKEND_DIR / "railway/station20260731free.csv",
    )
    parser.add_argument("--lines", type=Path, default=DEFAULT_LINE_CSV)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "station_match_output.json",
    )
    args = parser.parse_args()
    if args.output.resolve() in {
        args.input.resolve(),
        args.stations.resolve(),
        args.lines.resolve(),
    }:
        parser.error("출력 경로는 입력 JSON 및 역·노선 CSV 경로와 달라야 합니다.")
    try:
        route_output = json.loads(args.input.read_text(encoding="utf-8"))
        result = match_route_stations(
            route_output, StationMatcher(args.stations, args.lines)
        )
        result["inputPath"] = str(args.input.resolve())
        result["stationCsvPath"] = str(args.stations.resolve())
        result["lineCsvPath"] = str(args.lines.resolve())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"역 매칭 실행 오류: {exc}\n")
    summary = result["summary"]
    print(
        f"역 등장 {summary['stationOccurrences']}회 "
        f"(중복 제거 {summary['uniqueInputStations']}건): "
        f"성공 {summary['matched']}건, 실패 {summary['failed']}건"
    )
    print(f"결과: {args.output.resolve()}")


if __name__ == "__main__":
    main()
