"""검색된 패스 상위 5개의 적용 결론을 날짜마다 판정하고 검수한다."""

import argparse
import hashlib
import json
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from math import isfinite
from pathlib import Path
from typing import TypeVar

from build_pass_chunks import BACKEND_DIR, SCRIPT_DIR, build_catalog_chunks, write_json
from check_openai_embedding import REPO_ROOT
from dotenv import load_dotenv
from pass_judgment_models import DayReview, Finding, PassJudgment, Traveler
from pass_judgment_prompts import CHECKER_PROMPT, JUDGE_PROMPT
from pydantic import BaseModel

from app.errors import ProviderError
from app.llm import GPTWrapper, LLMSettings
from app.schemas.route import RouteResponse

DEFAULT_ROUTE = BACKEND_DIR / "tests/route_flow_output.json"
DEFAULT_RETRIEVAL = SCRIPT_DIR / "retrieval_experiment_output.json"
DEFAULT_OUTPUT = SCRIPT_DIR / "pass_judgment_output.json"
TOP_K = 5
CACHE_DIR = SCRIPT_DIR / "judgment_data"
WEEKDAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
T = TypeVar("T", bound=BaseModel)


def traveler_from(route_input: dict, override: Traveler | None) -> Traveler:
    data = {"age": route_input.get("age")}
    if override is not None:
        data.update(override.model_dump(exclude_unset=True))
    return Traveler.model_validate(data)


def itinerary(route: RouteResponse, traveler: Traveler) -> dict:
    days = []
    for day in route.days:
        weekday = day.date.weekday()
        segments = []
        for leg_index, leg in enumerate(day.legs, 1):
            for step_index, step in enumerate(leg.route, 1):
                segments.append(
                    {
                        "segment_id": f"{day.dayIndex}:{leg_index}:{step_index}",
                        "from_station": step.fromStation.name,
                        "to_station": step.toStation.name,
                        "from_prefecture": step.fromStation.prefecture,
                        "to_prefecture": step.toStation.prefecture,
                        "boarded_line": step.line,
                        "leg_departure_at": leg.departureAt.isoformat(),
                        "leg_arrival_at": leg.arrivalAt.isoformat(),
                    }
                )
        days.append(
            {
                "day_index": day.dayIndex,
                "date": day.date.isoformat(),
                "weekday": WEEKDAYS[weekday],
                "is_weekend": weekday >= 5,
                "is_japanese_public_holiday": None,
                "segments": segments,
            }
        )
    return {
        "timezone": route.timezone,
        "timing_basis": route.timingBasis,
        "traveler": {**traveler.model_dump(), "foreign_visitor_assumed": True},
        "days": days,
    }


def top_candidates(retrieval: dict, trip: dict) -> list[dict]:
    segments = {
        step["segment_id"]: step for day in trip["days"] for step in day["segments"]
    }
    seen = set()
    best: dict[str, dict] = {}
    for row in retrieval["segments"]:
        segment_id = row["segment_id"]
        step = segments.get(segment_id)
        raw_queries = [
            query["line"] for query in row["queries"] if query["kind"] == "a1"
        ]
        if (
            not step
            or segment_id in seen
            or (row["from_station"], row["to_station"])
            != (step["from_station"], step["to_station"])
            or raw_queries != [step["boarded_line"]]
        ):
            raise ValueError(f"검색 결과와 원본 경로가 다릅니다: {segment_id}")
        seen.add(segment_id)
        for hit in row["modes"]["a1_plus_a2"]["ranking"]:
            pass_id, score = hit["pass_id"], hit["score"]
            if not isfinite(score):
                raise ValueError(f"검색 점수가 올바르지 않습니다: {pass_id}")
            if pass_id not in best or score > best[pass_id]["score"]:
                query = row["queries"][hit["query_index"]]
                best[pass_id] = {
                    "pass_id": pass_id,
                    "score": score,
                    "segment_id": segment_id,
                    "query_kind": query["kind"],
                    "query_line": query["line"],
                    "retrieved_chunk_id": hit["chunk_id"],
                }
    if seen != set(segments) or not best:
        raise ValueError("검색 결과에 빠진 이동 구간이 있거나 패스 후보가 없습니다.")
    ordered = sorted(best.values(), key=lambda hit: (-hit["score"], hit["pass_id"]))[
        :TOP_K
    ]
    return [{**hit, "rank": rank} for rank, hit in enumerate(ordered, 1)]


def document_context(candidate: dict, manifest: list[dict]) -> tuple[dict, dict]:
    chunks = {
        chunk["chunk_id"]: chunk
        for chunk in manifest
        if chunk["pass_id"] == candidate["pass_id"]
    }
    if candidate["retrieved_chunk_id"] not in chunks:
        raise ValueError(
            f"검색 근거 청크가 문서 목록에 없습니다: {candidate['retrieved_chunk_id']}"
        )
    first = next(iter(chunks.values()))
    path = REPO_ROOT / first["document_path"]
    return {
        "pass_id": first["pass_id"],
        "pass_name": first["pass_name"],
        "retrieved_at": first["retrieved_at"],
        "document_markdown": path.read_text(encoding="utf-8-sig"),
        "chunk_index": [
            {
                field: chunk[field]
                for field in (
                    "chunk_id",
                    "heading",
                    "evidence_type",
                    "source_ids",
                    "coverage_rules",
                )
                if field in chunk
            }
            for chunk in chunks.values()
        ],
    }, chunks


def ask(
    settings: LLMSettings,
    schema: type[T],
    prompt: str,
    user_input: dict,
    *,
    offline: bool,
) -> T:
    content = json.dumps(user_input, ensure_ascii=False, sort_keys=True)
    signature = json.dumps(
        [settings.model_name, schema.model_json_schema(), prompt, content],
        ensure_ascii=False,
    )
    cache_path = CACHE_DIR / f"{hashlib.sha256(signature.encode()).hexdigest()}.json"
    if cache_path.exists():
        return schema.model_validate_json(cache_path.read_bytes())
    if offline:
        raise ValueError(f"캐시에 {schema.__name__} 응답이 없습니다.")
    with GPTWrapper(settings.api_key, settings.model_name) as client:
        client.client = client.client.with_options(timeout=120.0, max_retries=0)
        result = client.request(
            prompt, content, response_schema=schema, max_output_tokens=10000
        )
    if not isinstance(result, schema):
        raise ValueError(f"{schema.__name__} 형식의 응답을 받지 못했습니다.")
    write_json(cache_path, result.model_dump(mode="json"))
    return result


def claims_from(judgment: PassJudgment, trip: dict, chunks: dict) -> list[dict]:
    claims: list[dict] = []

    def add(scope_id: str, kind: str, finding: Finding) -> None:
        if set(finding.chunk_ids) - chunks.keys() or not finding.reason.strip():
            raise ValueError(
                f"{scope_id}:{kind}의 이유 또는 청크 ID가 올바르지 않습니다."
            )
        if finding.status != "insufficient_info" and not finding.chunk_ids:
            raise ValueError(f"{scope_id}:{kind}에 필요한 근거 청크가 없습니다.")
        claims.append(
            {
                **finding.model_dump(),
                "claim_id": f"{scope_id}:{kind}",
                "scope_id": scope_id,
                "kind": kind,
            }
        )

    def ordered_items(items: list, field: str, expected: list) -> dict:
        keyed = {getattr(item, field): item for item in items}
        if len(keyed) != len(items) or set(keyed) != set(expected):
            raise ValueError(
                f"{field} 판정이 누락되거나 중복되었습니다. 필요한 ID: {expected}"
            )
        return keyed

    add("trip", "eligibility", judgment.eligibility)
    days = ordered_items(
        judgment.days, "day_index", [day["day_index"] for day in trip["days"]]
    )
    for day in trip["days"]:
        index = day["day_index"]
        result = days[index]
        add(f"day:{index}", "date_rule", result.date_rule)
        segments = ordered_items(
            result.segments,
            "segment_id",
            [step["segment_id"] for step in day["segments"]],
        )
        for segment_id, segment in segments.items():
            add(segment_id, "coverage", segment.coverage)
            kinds = [finding.kind for finding in segment.fare_findings]
            if len(set(kinds)) != len(kinds):
                raise ValueError(f"{segment_id}의 요금 주장이 중복되었습니다.")
            for finding in segment.fare_findings:
                add(segment_id, finding.kind, finding)
    return claims


def source_record(chunk: dict) -> dict:
    return {
        field: chunk[field]
        for field in (
            "chunk_id",
            "heading",
            "document_path",
            "evidence_type",
            "sources",
        )
    }


def summarize_day(day: dict, claims: list[dict]) -> dict:
    by_id = {claim["claim_id"]: claim for claim in claims}
    eligibility_id = "trip:eligibility"
    date_id = f"day:{day['day_index']}:date_rule"
    eligibility, date_status = (
        by_id[key]["status"] for key in (eligibility_id, date_id)
    )
    segments = [
        {
            **step,
            "coverage_status": by_id[f"{step['segment_id']}:coverage"]["status"],
            "claim_ids": [
                claim["claim_id"]
                for claim in claims
                if claim["scope_id"] == step["segment_id"]
            ],
        }
        for step in day["segments"]
    ]
    counts = Counter(segment["coverage_status"] for segment in segments)
    if not segments:
        status = "no_segments"
    elif "does_not_apply" in (eligibility, date_status) or counts[
        "does_not_apply"
    ] == len(segments):
        status = "does_not_apply"
    elif eligibility == date_status == "applies" and counts["applies"]:
        status = "applies"
    elif (
        "insufficient_info" in (eligibility, date_status) or counts["insufficient_info"]
    ):
        status = "insufficient_info"
    else:
        status = "conditional"
    return {
        **day,
        "application_status": status,
        "date_status": date_status,
        "eligibility_status": eligibility,
        "date_claim_id": date_id,
        "eligibility_claim_id": eligibility_id,
        "coverage_counts": dict(counts),
        "segments": segments,
    }


def claims_for_day(day: dict, claims: list[dict]) -> list[dict]:
    scopes = {"trip", f"day:{day['day_index']}"}
    scopes.update(segment["segment_id"] for segment in day["segments"])
    return [claim for claim in claims if claim["scope_id"] in scopes]


def evidence_lines(chunks: dict) -> dict[str, dict]:
    evidence = {}
    for chunk in chunks.values():
        body = chunk["text"].partition("\n\n")[2]
        for index, line in enumerate(body.splitlines(), 1):
            if line.strip():
                evidence_id = f"{chunk['chunk_id']}#L{index}"
                evidence[evidence_id] = {
                    **source_record(chunk),
                    "evidence_id": evidence_id,
                    "quote": line.strip(),
                }
    return evidence


def validate_day_review(
    day: dict, claims: list[dict], review: DayReview, evidence: dict[str, dict]
) -> dict:
    if (review.day_index, review.date) != (day["day_index"], day["date"]):
        raise ValueError("Checker의 일자 ID 또는 날짜가 입력과 다릅니다.")
    scope_ids = {claim["scope_id"] for claim in claims}
    if any(issue.scope_id not in scope_ids for issue in review.issues):
        raise ValueError("Checker가 대상 날짜 이외의 구간을 검수했습니다.")

    def citations_for(ids: list[str]) -> list[dict]:
        return [evidence[key] for key in dict.fromkeys(ids) if key in evidence]

    citations = citations_for(review.evidence_ids)
    verdict, reason = review.verdict, review.reason
    if not reason.strip():
        raise ValueError("Checker의 일자별 검수 이유가 비어 있습니다.")
    if (
        verdict != "neutral"
        and day["segments"]
        and (not citations or set(review.evidence_ids).difference(evidence))
    ):
        verdict, reason = "neutral", "유효한 근거 인용을 확인할 수 없습니다. " + reason
    issues = [
        {
            **issue.model_dump(exclude={"evidence_ids"}),
            "citations": citations_for(issue.evidence_ids),
        }
        for issue in review.issues
    ]
    accepted = verdict == "entailment" and not issues
    return {
        **day,
        "draft_application_status": day["application_status"],
        "application_status": day["application_status"]
        if accepted
        else "insufficient_info",
        "reason": reason,
        "sources": citations,
        "checker": {
            "verdict": verdict,
            "state": "checked" if accepted else "needs_review",
            "issues": issues,
        },
    }


def day_review_input(draft: dict) -> dict:
    # 같은 leg 안의 모든 환승 구간에는 각 열차의 시간이 아닌 이동 전체 시간만 있다.
    windows = {}
    segments = []
    for step in draft["segments"]:
        segment = dict(step)
        leg_id = segment["segment_id"].rsplit(":", 1)[0]
        window = {
            "leg_id": leg_id,
            "departure_at": segment.pop("leg_departure_at"),
            "arrival_at": segment.pop("leg_arrival_at"),
        }
        windows.setdefault(leg_id, window)
        segments.append({**segment, "leg_id": leg_id})
    return {
        **draft,
        "segments": segments,
        "leg_time_windows": list(windows.values()),
    }


def check_days(
    trip: dict,
    document: dict,
    chunks: dict,
    claims: list[dict],
    checker: LLMSettings,
    *,
    offline: bool,
    prompt: str = CHECKER_PROMPT,
) -> list[dict]:
    results = []
    evidence = evidence_lines(chunks)
    excerpts = {key: row["quote"] for key, row in evidence.items()}
    for day in trip["days"]:
        scoped_claims = claims_for_day(day, claims)
        draft = summarize_day(day, scoped_claims)
        checker_input = {
            "pass_document": document,
            "timezone": trip["timezone"],
            "timing_basis": trip["timing_basis"],
            "traveler": trip["traveler"],
            "travel_dates": [item["date"] for item in trip["days"]],
            "day_judgment": day_review_input(draft),
            "supporting_claims": scoped_claims,
            "evidence_lines": excerpts,
        }
        review = ask(checker, DayReview, prompt, checker_input, offline=offline)
        try:
            checked = validate_day_review(draft, scoped_claims, review, evidence)
        except ValueError as exc:
            review = ask(
                checker,
                DayReview,
                prompt,
                {**checker_input, "validation_feedback": str(exc)},
                offline=offline,
            )
            checked = validate_day_review(draft, scoped_claims, review, evidence)
        results.append(checked)
    return results


def evaluate(
    candidate: dict,
    trip: dict,
    manifest: list[dict],
    judge: LLMSettings,
    checker: LLMSettings,
    *,
    offline: bool,
    judge_prompt: str = JUDGE_PROMPT,
    checker_prompt: str = CHECKER_PROMPT,
) -> dict:
    document, chunks = document_context(candidate, manifest)
    document_retrieved_at = document.pop("retrieved_at")
    context = {"itinerary": trip, "pass_document": document}
    feedback: dict = {}
    checks = []
    for attempt in (1, 2):
        draft = ask(
            judge, PassJudgment, judge_prompt, {**context, **feedback}, offline=offline
        )
        try:
            claims = claims_from(draft, trip, chunks)
        except ValueError as exc:
            if attempt == 2:
                raise
            feedback = {"revision_feedback": str(exc)}
            checks.append({"attempt": attempt, "validation_error": str(exc)})
            continue
        days = check_days(
            trip,
            document,
            chunks,
            claims,
            checker,
            offline=offline,
            prompt=checker_prompt,
        )
        issues = [
            {field: day[field] for field in ("day_index", "date", "reason", "checker")}
            for day in days
            if day["checker"]["state"] == "needs_review"
        ]
        checks.append({"attempt": attempt, "days_needing_review": issues})
        if not issues or attempt == 2:
            return {
                **candidate,
                "pass_name": document["pass_name"],
                "document_retrieved_at": document_retrieved_at,
                "state": "needs_review" if issues else "checked",
                "days": days,
                "claims": [
                    {
                        **claim,
                        "sources": [
                            source_record(chunks[key]) for key in claim["chunk_ids"]
                        ],
                    }
                    for claim in claims
                ],
                "review_attempts": checks,
            }
        feedback = {
            "previous_judgment": draft.model_dump(),
            "revision_feedback": issues,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", type=Path, default=DEFAULT_ROUTE)
    parser.add_argument("--retrieval", type=Path, default=DEFAULT_RETRIEVAL)
    parser.add_argument("--traveler", type=Path, help="익명 여행자 조건 JSON")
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
            raise ValueError("이 PoC는 OpenAI 판정·Checker 모델 ID를 사용합니다.")
        route_input = json.loads(args.route.read_bytes())
        route = RouteResponse.model_validate(route_input)
        override = (
            Traveler.model_validate_json(args.traveler.read_bytes())
            if args.traveler
            else None
        )
        traveler = traveler_from(route_input, override)
        trip = itinerary(route, traveler)
        candidates = top_candidates(json.loads(args.retrieval.read_bytes()), trip)
        manifest = build_catalog_chunks()
        for candidate in candidates:
            document_context(candidate, manifest)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"패스 판정 입력 오류: {exc}\n")

    results = []
    with ThreadPoolExecutor(max_workers=TOP_K) as pool:
        tasks = {
            pool.submit(
                evaluate,
                candidate,
                trip,
                manifest,
                judge,
                checker,
                offline=args.offline,
            ): candidate
            for candidate in candidates
        }
        for task in as_completed(tasks):
            candidate = tasks[task]
            try:
                result = task.result()
            except (OSError, ValueError, KeyError, TypeError, ProviderError) as exc:
                result = {**candidate, "state": "error", "error": str(exc)}
                if isinstance(exc, ProviderError):
                    result["provider_status"] = getattr(
                        exc.__cause__, "status_code", None
                    )
            results.append(result)
            print(f"{candidate['pass_id']} | {result['state']}", flush=True)
    final_days = [day for result in results for day in result.get("days", [])]
    report = {
        "judge_model": judge.model_name,
        "checker_model": checker.model_name,
        "verification_basis": "local_document_summary_and_original_route",
        "verification_unit": "pass_day",
        "ranking_basis": "maximum_similarity_per_pass_across_trip",
        "itinerary": trip,
        "summary": {
            "expected_day_reviews": len(candidates) * len(trip["days"]),
            "completed_day_reviews": len(final_days),
            "checker_verdicts": dict(
                Counter(day["checker"]["verdict"] for day in final_days)
            ),
            "application_statuses": dict(
                Counter(day["application_status"] for day in final_days)
            ),
        },
        "passes": sorted(results, key=lambda row: row["rank"]),
    }
    write_json(DEFAULT_OUTPUT, report)
    print(f"결과: {DEFAULT_OUTPUT}")
    if any(result["state"] == "error" for result in results):
        parser.exit(
            1, "일부 패스 판정에 실패했습니다. 결과 파일의 error를 확인하세요.\n"
        )


if __name__ == "__main__":
    main()
