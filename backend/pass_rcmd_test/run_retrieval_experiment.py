"""같은 패스 문서 인덱스에서 a1 검색과 a1+a2 검색을 비교한다."""

import argparse
import hashlib
import json
import os
from contextlib import closing
from statistics import mean
from uuid import NAMESPACE_URL, uuid5

from build_pass_chunks import (
    DEFAULT_CHUNK_OUTPUT,
    SCRIPT_DIR,
    build_catalog_chunks,
    write_json,
)
from check_openai_embedding import DEFAULT_MODEL, REPO_ROOT
from dotenv import load_dotenv
from openai import APIConnectionError, APIStatusError, OpenAI
from qdrant_client import QdrantClient, models

DIMENSIONS = 1536
QUERY_TOP_K = 3
CUTOFFS = (3, 5)
MODES = ("a1", "a1_plus_a2")
WORK_DIR = SCRIPT_DIR / "retrieval_data"
REPORT_PATH = SCRIPT_DIR / "retrieval_experiment_output.json"
TRACE_FIELDS = (
    "pass_id",
    "chunk_id",
    "heading",
    "topic",
    "evidence_type",
    "source_ids",
    "document_path",
)


def query_specs(
    start: str, end: str, raw_line: str, line_candidates: list[str]
) -> list[dict]:
    return [
        {
            "kind": "a1" if index == 0 else "a2",
            "line": line,
            "text": f"路線：{line}\n区間：{start} → {end}",
        }
        for index, line in enumerate([raw_line, *line_candidates])
    ]


def experiment_cases(chunks: list[dict]) -> list[dict]:
    route = json.loads(
        (SCRIPT_DIR / "station_match_output.json").read_text(encoding="utf-8")
    )
    expected = json.loads(
        (SCRIPT_DIR / "retrieval_expectations.json").read_text(encoding="utf-8")
    )
    chunk_lookup = {chunk["chunk_id"]: chunk for chunk in chunks}
    cases = []
    for day in route["days"]:
        for leg_index, leg in enumerate(day["legs"], start=1):
            for step_index, step in enumerate(leg["route"], start=1):
                case_id = f"{day['dayIndex']}:{leg_index}:{step_index}"
                start, end = step["fromStation"]["name"], step["toStation"]["name"]
                raw_line = step["boarded_line"]
                label = expected.get(case_id)
                if label is None or label["route"] != [start, end, raw_line]:
                    raise ValueError(
                        f"{case_id}: 비교할 경로와 사전 기대 후보가 일치하지 않습니다."
                    )
                cases.append(
                    {
                        "segment_id": case_id,
                        "from_station": start,
                        "to_station": end,
                        "expected": [
                            {
                                "pass_id": chunk_lookup[chunk_id]["pass_id"],
                                "chunk_id": chunk_id,
                            }
                            for chunk_id in label["expected_chunks"]
                        ],
                        "queries": query_specs(
                            start, end, raw_line, step["line_candidates"]
                        ),
                    }
                )
    if not cases or {case["segment_id"] for case in cases} != set(expected):
        raise ValueError("경로와 사전 평가 목록의 구간이 일치하지 않습니다.")
    return cases


def text_vectors(texts: list[str], *, offline: bool) -> tuple[dict, dict]:
    cache_path = WORK_DIR / f"{DEFAULT_MODEL}-{DIMENSIONS}.json"
    cache = (
        json.loads(cache_path.read_text(encoding="utf-8"))
        if cache_path.exists()
        else {}
    )
    keys = {text: hashlib.sha256(text.encode()).hexdigest() for text in texts}
    missing = [
        text
        for text, key in keys.items()
        if key not in cache or len(cache[key]) != DIMENSIONS
    ]
    prompt_tokens = 0
    if missing:
        if offline:
            raise ValueError(f"캐시에 임베딩 {len(missing)}개가 없습니다.")
        load_dotenv(REPO_ROOT / ".env", override=False)
        key = os.getenv("OPENAI_API_KEY", "").strip()
        if not key:
            raise ValueError("OPENAI_API_KEY가 설정되어 있지 않습니다.")
        with OpenAI(api_key=key, timeout=30.0, max_retries=0) as client:
            response = client.embeddings.create(
                model=DEFAULT_MODEL, dimensions=DIMENSIONS, input=missing
            )
        vectors = {item.index: item.embedding for item in response.data}
        if set(vectors) != set(range(len(missing))) or any(
            len(vector) != DIMENSIONS for vector in vectors.values()
        ):
            raise ValueError(
                "OpenAI 임베딩 응답의 개수 또는 벡터 차원이 올바르지 않습니다."
            )
        cache.update({keys[text]: vectors[index] for index, text in enumerate(missing)})
        write_json(cache_path, cache)
        prompt_tokens = response.usage.prompt_tokens
    return {text: cache[key] for text, key in keys.items()}, {
        "new_vectors": len(missing),
        "reused_vectors": len(keys) - len(missing),
        "input_tokens": prompt_tokens,
    }


def build_index(client: QdrantClient, chunks: list[dict], vectors: dict) -> str:
    fingerprint = json.dumps(
        [DEFAULT_MODEL, DIMENSIONS, chunks], sort_keys=True, ensure_ascii=False
    )
    collection = f"pass_chunks_{hashlib.sha256(fingerprint.encode()).hexdigest()[:20]}"
    if not client.collection_exists(collection):
        client.create_collection(
            collection_name=collection,
            vectors_config=models.VectorParams(
                size=DIMENSIONS, distance=models.Distance.COSINE
            ),
        )
    if client.count(collection, exact=True).count != len(chunks):
        client.upsert(
            collection_name=collection,
            points=[
                models.PointStruct(
                    id=str(uuid5(NAMESPACE_URL, chunk["chunk_id"])),
                    vector=vectors[chunk["text"]],
                    payload=chunk,
                )
                for chunk in chunks
            ],
        )
    if client.count(collection, exact=True).count != len(chunks):
        raise ValueError("Qdrant의 청크 수가 검색 대상과 일치하지 않습니다.")
    return collection


def search_query(
    client: QdrantClient, collection: str, vector: list[float], limit: int
) -> list[dict]:
    points = client.query_points(
        collection_name=collection,
        query=vector,
        limit=limit,
        with_payload=list(TRACE_FIELDS),
    ).points
    hits = [{**(point.payload or {}), "score": point.score} for point in points]
    return sorted(hits, key=lambda hit: (-hit["score"], hit["chunk_id"]))


def distinct_passes(hits: list[dict]) -> list[dict]:
    by_pass = {}
    for hit in hits:
        by_pass.setdefault(hit["pass_id"], hit)
    return list(by_pass.values())


def compare_mode(queries: list[dict]) -> dict:
    hits = [
        {**hit, "query_index": index}
        for index, query in enumerate(queries)
        for hit in query["pass_hits"]
    ]
    hits.sort(key=lambda hit: (-hit["score"], hit["query_index"], hit["pass_id"]))
    ranking = distinct_passes(hits)
    return {
        "ranking": [
            {**hit, "rank": index} for index, hit in enumerate(ranking, start=1)
        ],
        "candidate_pass_ids": list(
            dict.fromkeys(
                hit["pass_id"]
                for query in queries
                for hit in query["pass_hits"][:QUERY_TOP_K]
            )
        ),
    }


def score_case(case: dict, query_hits: dict[str, list[dict]]) -> dict:
    queries = []
    for query in case["queries"]:
        chunk_hits = query_hits[query["text"]]
        queries.append(
            {
                **query,
                "chunk_hits": chunk_hits,
                "pass_hits": distinct_passes(chunk_hits),
            }
        )
    return {
        **case,
        "queries": queries,
        "modes": {"a1": compare_mode(queries[:1]), "a1_plus_a2": compare_mode(queries)},
    }


def expected_hits(
    cases: list[dict], mode: str, k: int | None = None
) -> set[tuple[str, str]]:
    found = set()
    for case in cases:
        result = case["modes"][mode]
        ids = (
            {row["pass_id"] for row in result["ranking"][:k]}
            if k is not None
            else set(result["candidate_pass_ids"])
        )
        found.update(
            (case["segment_id"], expectation["pass_id"])
            for expectation in case["expected"]
            if expectation["pass_id"] in ids
        )
    return found


def summary_for(cases: list[dict]) -> dict:
    total = sum(len({item["pass_id"] for item in case["expected"]}) for case in cases)

    def compare_expected(k: int | None = None) -> dict:
        baseline = expected_hits(cases, "a1", k)
        expanded = expected_hits(cases, "a1_plus_a2", k)
        return {
            "found": {"a1": len(baseline), "a1_plus_a2": len(expanded)},
            "gained": sorted(expanded - baseline),
            "lost": sorted(baseline - expanded),
        }

    return {
        "expected_segment_pass_pairs": total,
        "at_k": {str(k): compare_expected(k) for k in CUTOFFS},
        "query_top_k_union": compare_expected(),
        "mean_candidates_per_segment": {
            mode: mean(len(case["modes"][mode]["candidate_pass_ids"]) for case in cases)
            for mode in MODES
        },
        "trip_pass_ids": {
            mode: sorted(
                {
                    pass_id
                    for case in cases
                    for pass_id in case["modes"][mode]["candidate_pass_ids"]
                }
            )
            for mode in MODES
        },
    }


def run(*, offline: bool) -> dict:
    chunks = build_catalog_chunks(output_path=DEFAULT_CHUNK_OUTPUT)
    indexed = [chunk for chunk in chunks if chunk["candidate_retrieval"] is True]
    if not indexed:
        raise ValueError("검색 인덱스에 넣을 청크가 없습니다.")
    cases = experiment_cases(indexed)
    write_json(DEFAULT_CHUNK_OUTPUT, chunks)
    query_texts = list(
        dict.fromkeys(query["text"] for case in cases for query in case["queries"])
    )
    vectors, usage = text_vectors(
        [*(chunk["text"] for chunk in indexed), *query_texts], offline=offline
    )
    db_path = WORK_DIR / "qdrant"
    db_path.mkdir(parents=True, exist_ok=True)
    with closing(QdrantClient(path=str(db_path))) as client:
        collection = build_index(client, indexed, vectors)
        query_hits = {
            text: search_query(client, collection, vectors[text], len(indexed))
            for text in query_texts
        }
    scored = [score_case(case, query_hits) for case in cases]
    control = next((case for case in scored if len(case["queries"]) > 1), scored[0])
    without_a2 = score_case(
        {
            **control,
            "queries": query_specs(
                control["from_station"],
                control["to_station"],
                control["queries"][0]["line"],
                [],
            ),
        },
        query_hits,
    )
    if without_a2["modes"]["a1_plus_a2"] != control["modes"]["a1"]:
        raise ValueError("a2가 없을 때 a1 검색 결과가 달라졌습니다.")
    return {
        "model": DEFAULT_MODEL,
        "dimensions": DIMENSIONS,
        "collection": collection,
        "indexed_chunks": len(indexed),
        "all_chunks": len(chunks),
        "unique_queries": len(query_texts),
        "query_top_k": QUERY_TOP_K,
        "embedding_usage": usage,
        "no_a2_control": {"segment_id": control["segment_id"], "same_as_a1": True},
        "summary": summary_for(scored),
        "segments": scored,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--offline", action="store_true", help="캐시에 있는 벡터만 사용"
    )
    args = parser.parse_args()
    try:
        report = run(offline=args.offline)
        write_json(REPORT_PATH, report)
    except APIConnectionError:
        parser.exit(1, "OpenAI API에 연결하지 못했습니다.\n")
    except APIStatusError as exc:
        parser.exit(1, f"OpenAI 임베딩 요청 실패 (HTTP {exc.status_code})\n")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"검색 실험 실행 오류: {exc}\n")
    print(
        f"구간 {len(report['segments'])}개 | 검색 절 {report['indexed_chunks']}개 | 검색어 {report['unique_queries']}개"
    )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print(f"결과: {REPORT_PATH}")


if __name__ == "__main__":
    main()
