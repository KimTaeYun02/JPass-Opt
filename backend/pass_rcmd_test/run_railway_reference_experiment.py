"""철도 CSV 보조 정보가 패스 적용 판단의 불확실성을 줄이는지 비교한다."""

import argparse
import csv
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from build_pass_chunks import BACKEND_DIR, SCRIPT_DIR, build_catalog_chunks, write_json
from check_openai_embedding import REPO_ROOT
from dotenv import load_dotenv
from match_stations import DEFAULT_LINE_CSV, StationMatcher, normalize_name
from pass_judgment_prompts import CHECKER_PROMPT, JUDGE_PROMPT
from run_pass_judgment import (
    DEFAULT_RETRIEVAL,
    DEFAULT_ROUTE,
    evaluate,
    itinerary,
    top_candidates,
    traveler_from,
)

from app.errors import ProviderError
from app.llm import LLMSettings
from app.schemas.route import RouteResponse

STATIONS_PATH = BACKEND_DIR / "railway/station20260731free.csv"
OUTPUT = SCRIPT_DIR / "railway_reference_experiment_output.json"
TARGET_PASSES = ("jr_tokyowide_pass", "tokyo_free_ticket")
RAILWAY_EVIDENCE = """
In this experiment, some itineraries include station and line CSV references.
They may corroborate station identity, address and which CSV lines serve both station groups.
Use boarded_line to identify the traveled route. A shared CSV line is only a candidate and does not establish boarding, seat type, or travel via that line.
The CSV does not describe pass coverage, operator membership in a pass, or fare areas.
When using an address, respect any explicit distinction between a stated city area and a smaller designated fare area.
Use the pass document to determine whether the operator, route, boundary, or fare conditions are covered.
Keep unresolved coverage unresolved if the document and the CSV together do not establish it.
"""


def railway_references(route: RouteResponse) -> dict[str, dict]:
    matcher = StationMatcher(STATIONS_PATH)
    with DEFAULT_LINE_CSV.open(encoding="utf-8-sig", newline="") as file:
        lines = {
            row["line_cd"]: row
            for row in csv.DictReader(file)
            if row["e_status"] == "0"
        }
    records = {row["station_cd"]: row for row in matcher.stations}

    def endpoint(station: dict) -> dict:
        match = matcher.match(station)
        record = records.get(match["station_cd"], {})
        return {
            "status": match["status"],
            "method": match["method"],
            "station_cd": match["station_cd"],
            "station_group_cd": match["station_g_cd"],
            "address": record.get("address"),
        }

    references = {}
    for day in route.days:
        for leg_idx, leg in enumerate(day.legs, 1):
            for step_idx, step in enumerate(leg.route, 1):
                origin, destination = (
                    endpoint(station.model_dump())
                    for station in (step.fromStation, step.toStation)
                )
                first = matcher.lines_by_station_group.get(
                    origin["station_group_cd"], {}
                )
                second = matcher.lines_by_station_group.get(
                    destination["station_group_cd"], {}
                )
                common = first.keys() & second.keys() & lines.keys()
                references[f"{day.dayIndex}:{leg_idx}:{step_idx}"] = {
                    "from_station_csv": origin,
                    "to_station_csv": destination,
                    "common_line_candidates": [
                        {
                            "line_cd": code,
                            "line_name": lines[code]["line_name"],
                            "company_cd": lines[code]["company_cd"],
                            "name_matches_boarded_prefix": normalize_name(
                                step.line
                            ).startswith(normalize_name(lines[code]["line_name"])),
                        }
                        for code in sorted(common)
                    ],
                }
    return references


def enrich_trip(trip: dict, references: dict) -> dict:
    return {
        **trip,
        "days": [
            {
                **day,
                "segments": [
                    {**step, "railway_csv_reference": references[step["segment_id"]]}
                    for step in day["segments"]
                ],
            }
            for day in trip["days"]
        ],
    }


def compare(baseline: dict, enriched: dict) -> dict:
    days = []
    for old, new in zip(baseline["days"], enriched["days"], strict=True):
        by_variant = (
            {c["claim_id"]: c for c in baseline["claims"]},
            {c["claim_id"]: c for c in enriched["claims"]},
        )
        changes = []
        for before, after in zip(old["segments"], new["segments"], strict=True):
            segment_id = before["segment_id"]
            first, second = (claims[f"{segment_id}:coverage"] for claims in by_variant)
            if first["status"] == second["status"] != "insufficient_info":
                continue
            changes.append(
                {
                    "segment_id": segment_id,
                    "from_station": before["from_station"],
                    "to_station": before["to_station"],
                    "baseline": first,
                    "with_railway_csv": second,
                }
            )
        days.append(
            {
                "date": old["date"],
                "day_status": [old["application_status"], new["application_status"]],
                "checker_verdicts": [
                    old["checker"]["verdict"],
                    new["checker"]["verdict"],
                ],
                "coverage_counts": [old["coverage_counts"], new["coverage_counts"]],
                "changed_or_unresolved_segments": changes,
            }
        )
    return {"pass_id": baseline["pass_id"], "days": days}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--offline", action="store_true", help="캐시에 존재하는 LLM 응답만 사용"
    )
    args = parser.parse_args()
    logging.getLogger("app.llm.llm_wrapper").disabled = True
    try:
        load_dotenv(REPO_ROOT / ".env", override=False)
        judge = LLMSettings.from_env(model_env="OPENAI_PASS_JUDGE_MODEL")
        checker = LLMSettings.from_env(model_env="OPENAI_PASS_CHECKER_MODEL")
        if judge.provider != "gpt" or checker.provider != "gpt":
            raise ValueError("이 실험은 OpenAI 판정·Checker 모델 ID를 사용합니다.")
        raw = json.loads(DEFAULT_ROUTE.read_bytes())
        route = RouteResponse.model_validate(raw)
        trip = itinerary(route, traveler_from(raw, None))
        candidates = {
            candidate["pass_id"]: candidate
            for candidate in top_candidates(
                json.loads(DEFAULT_RETRIEVAL.read_bytes()), trip
            )
        }
        manifest = build_catalog_chunks()
        references = railway_references(route)
        variants = {"baseline": trip, "with_railway_csv": enrich_trip(trip, references)}
        outcomes: dict[str, dict] = {variant: {} for variant in variants}
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = {
                pool.submit(
                    evaluate,
                    candidates[pid],
                    request,
                    manifest,
                    judge,
                    checker,
                    offline=args.offline,
                    judge_prompt=JUDGE_PROMPT + RAILWAY_EVIDENCE,
                    checker_prompt=CHECKER_PROMPT + RAILWAY_EVIDENCE,
                ): (variant, pid)
                for variant, request in variants.items()
                for pid in TARGET_PASSES
            }
            for task in as_completed(tasks):
                variant, pid = tasks[task]
                outcomes[variant][pid] = task.result()
                print(
                    f"{variant} | {pid} | {outcomes[variant][pid]['state']}", flush=True
                )
        comparison = [
            compare(outcomes["baseline"][pid], outcomes["with_railway_csv"][pid])
            for pid in TARGET_PASSES
        ]
        write_json(
            OUTPUT,
            {
                "variant_order": list(variants),
                "judge_model": judge.model_name,
                "checker_model": checker.model_name,
                "railway_sources": [
                    str(path.relative_to(REPO_ROOT))
                    for path in (STATIONS_PATH, DEFAULT_LINE_CSV)
                ],
                "itinerary": trip,
                "railway_references": references,
                "comparison": comparison,
                "outcomes": outcomes,
            },
        )
    except (OSError, ValueError, KeyError, TypeError, ProviderError) as exc:
        parser.exit(1, f"철도 CSV 비교 실험 오류: {exc}\n")
    print(f"결과: {OUTPUT}")


if __name__ == "__main__":
    main()
