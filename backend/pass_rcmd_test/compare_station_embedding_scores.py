"""Wide Pass 도부철도 청크와 도부 닛코선 내외 역명의 코사인 유사도를 비교한다."""

import csv
import json
import os
import sys
from collections import defaultdict
from math import sqrt
from statistics import mean

from build_pass_chunks import split_sections
from check_openai_embedding import DEFAULT_MODEL, REPO_ROOT
from dotenv import load_dotenv
from openai import APIConnectionError, APIStatusError, OpenAI

BACKEND = REPO_ROOT / "backend"
PASS_DIR = BACKEND / "passes/jr_tokyowide_pass"
CHUNK_ID = "jr_tokyowide_pass:04"
TARGET_LINE_CD = "21003"
CONTROL_STATIONS = (
    "鬼怒川温泉",
    "鬼怒川公園",
    "浅草",
    "とうきょうスカイツリー",
    "北千住",
    "佐野",
    "新宿御苑前",
    "四ツ谷",
    "テレコムセンター",
)
OUTPUT_PATH = BACKEND / "pass_rcmd_test/station_embedding_score_output.json"


def get_chunk() -> tuple[str, str]:
    metadata = json.loads((PASS_DIR / "metadata.json").read_text(encoding="utf-8"))
    heading = next(
        section["heading"]
        for section in metadata["sections"]
        if section["chunk_id"] == CHUNK_ID
    )
    markdown = (PASS_DIR / "document.md").read_text(encoding="utf-8")
    section = dict(split_sections(markdown, 2))[heading]
    body = "\n".join(
        line for line in section.splitlines() if not line.startswith("出典:")
    )
    return heading, f"パス名：{metadata['name']}\n{heading}\n\n{body.strip()}"


def get_station_lines() -> dict[str, set[str]]:
    station_lines: dict[str, set[str]] = defaultdict(set)
    path = BACKEND / "railway/station20260731free.csv"
    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            if row["e_status"] == "0":
                station_lines[row["station_name"]].add(row["line_cd"])
    return station_lines


def cosine(first: list[float], second: list[float]) -> float:
    inner_product = sum(a * b for a, b in zip(first, second, strict=True))
    return inner_product / sqrt(sum(a * a for a in first) * sum(b * b for b in second))


def main() -> int:
    load_dotenv(REPO_ROOT / ".env", override=False)
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        print("OPENAI_API_KEY가 설정되어 있지 않습니다.", file=sys.stderr)
        return 1

    station_lines = get_station_lines()
    on_line = sorted(
        name for name, codes in station_lines.items() if TARGET_LINE_CD in codes
    )
    if not on_line or any(
        name not in station_lines or TARGET_LINE_CD in station_lines[name]
        for name in CONTROL_STATIONS
    ):
        print(
            "역 CSV에서 실험 대상 또는 비교 역을 확인할 수 없습니다.", file=sys.stderr
        )
        return 1
    station_names = [*on_line, *CONTROL_STATIONS]
    heading, chunk_text = get_chunk()
    model = os.getenv("OPENAI_EMBEDDING_MODEL", "").strip() or DEFAULT_MODEL
    try:
        with OpenAI(api_key=key, timeout=30.0, max_retries=0) as client:
            result = client.embeddings.create(
                model=model, input=[chunk_text, *station_names]
            )
    except APIConnectionError:
        print("OpenAI API에 연결하지 못했습니다.", file=sys.stderr)
        return 1
    except APIStatusError as exc:
        print(f"OpenAI 임베딩 요청 실패 (HTTP {exc.status_code})", file=sys.stderr)
        return 1

    vectors = {item.index: item.embedding for item in result.data}
    if vectors.keys() != set(range(len(station_names) + 1)):
        print(
            "요청한 텍스트에 대응하는 임베딩을 모두 받지 못했습니다.", file=sys.stderr
        )
        return 1
    chunk_vector = vectors[0]
    rows = []
    for index, name in enumerate(station_names, start=1):
        rows.append(
            {
                "station": name,
                "line_codes": sorted(station_lines[name]),
                "on_target_line": TARGET_LINE_CD in station_lines[name],
                "name_in_chunk": name in chunk_text,
                "cosine_similarity": cosine(chunk_vector, vectors[index]),
            }
        )
    rows.sort(key=lambda row: row["cosine_similarity"], reverse=True)

    summary = []
    for belongs in (True, False):
        for mentioned in (None, True, False):
            scores = [
                row["cosine_similarity"]
                for row in rows
                if row["on_target_line"] == belongs
                and (mentioned is None or row["name_in_chunk"] == mentioned)
            ]
            if scores:
                summary.append(
                    {
                        "on_target_line": belongs,
                        "name_in_chunk": mentioned,
                        "count": len(scores),
                        "mean": mean(scores),
                        "min": min(scores),
                        "max": max(scores),
                    }
                )
    report = {
        "model": result.model,
        "dimensions": len(chunk_vector),
        "input_tokens": result.usage.prompt_tokens,
        "chunk_id": CHUNK_ID,
        "heading": heading,
        "chunk_text": chunk_text,
        "target_line_cd": TARGET_LINE_CD,
        "query_format": "station_name_only",
        "summary": summary,
        "scores": rows,
    }
    OUTPUT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"{result.model} | {len(chunk_vector)}차원 | 청크 1개·역 {len(rows)}개")
    print(f"결과: {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
