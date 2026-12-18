"""패스 Markdown 문서에서 검색용 청크 검토 JSON을 만든다."""

import argparse
import json
import re
from os.path import relpath
from pathlib import Path
from tempfile import NamedTemporaryFile

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = SCRIPT_DIR.parent
DEFAULT_CATALOG = BACKEND_DIR / "passes/catalog.json"
DEFAULT_CHUNK_OUTPUT = SCRIPT_DIR / "pass_chunks.json"
IMAGE_LINK = re.compile(r"!\[[^\]\n]*\]\([^\n)]*\)")
COVERAGE_SCOPE_TYPES = {"operator", "line", "section", "area", "station", "train"}
COVERAGE_COMPLETENESS = {"exhaustive", "partial", "example", "unknown"}
SECTION_SOURCES = {
    "기본 정보": "document_metadata",
    "가격": "official_text",
    "이용 조건": "official_text",
    "주의사항": "official_text",
}


def split_sections(text: str, level: int) -> list[tuple[str, str]]:
    """지정한 제목 레벨에서 나누고, 더 깊은 제목은 각 절 본문에 남긴다."""
    headings = list(re.finditer(rf"^{'#' * level}[ \t]+(.+)$", text, re.MULTILINE))
    first_heading = headings[0].start() if headings else len(text)
    sections = (
        [("", text[:first_heading].strip())] if text[:first_heading].strip() else []
    )
    ends = [heading.start() for heading in headings[1:]] + [len(text)]
    for heading, end in zip(headings, ends):
        sections.append((heading[1].strip(), text[heading.end() : end].strip()))
    return sections


def coverage_parts(body: str) -> list[tuple[list[str], str, str]]:
    """적용 범위의 공식 본문, 지도 전사, 지도 해석 지침을 구분한다."""
    parts = []
    for heading, content in split_sections(body, 3):
        heading_path = [heading] if heading else []
        if heading != "地図による利用可能エリア":
            source = (
                "official_text" if heading == "공식 페이지 본문" else "unclassified"
            )
            parts.append((heading_path, source, content))
            continue

        transcript = []
        notes = []
        for subheading, text in split_sections(content, 4):
            if subheading == "地図の解釈上の注意":
                notes.append(([*heading_path, subheading], "editorial_note", text))
            elif subheading != "出典":
                transcript.append(f"#### {subheading}\n{text}" if subheading else text)
        parts.append((heading_path, "map_transcription", "\n\n".join(transcript)))
        parts.extend(notes)
    return parts


def build_chunks(path: Path) -> list[dict]:
    markdown = path.read_text(encoding="utf-8-sig")
    titles = split_sections(markdown, 1)
    name = titles[0][1].split("\n", 1)[0] if titles and titles[0][0] else ""
    sections = split_sections(markdown, 2)
    metadata = dict(sections).get("기본 정보", "")
    pass_id = re.search(r"^-\s*패스 ID\s*:[ \t]*(\S+)[ \t]*$", metadata, re.MULTILINE)
    source_url = re.search(
        r"^-\s*공식 URL\s*:[ \t]*(https?://\S+)[ \t]*$", metadata, re.MULTILINE
    )
    if not name or name.startswith("#") or not pass_id or not source_url:
        raise ValueError(f"{path.name}에서 패스명, 패스 ID, 공식 URL을 확인하세요.")

    document_id = f"{pass_id[1]}_document"
    document_path = relpath(path.resolve(), BACKEND_DIR.parent)
    chunks = []
    for section, body in sections:
        if not section:
            continue
        if section == "적용 범위":
            parts = coverage_parts(body)
        else:
            parts = [([], SECTION_SOURCES.get(section, "unclassified"), body)]
        for headings, source_kind, content in parts:
            content = IMAGE_LINK.sub("", content).strip()
            if not content:
                continue
            heading_path = [section, *headings]
            chunks.append(
                {
                    "chunk_id": f"{document_id}:{len(chunks) + 1:02d}",
                    "pass_id": pass_id[1],
                    "pass_name": name,
                    "document_id": document_id,
                    "section": section,
                    "heading_path": heading_path,
                    "text": f"{name}\n{' / '.join(heading_path)}\n\n{content}",
                    "document_path": document_path,
                    "source_url": source_url[1],
                    "source_kind": source_kind,
                    "indexable": source_kind in {"official_text", "map_transcription"},
                }
            )
    if not chunks:
        raise ValueError(f"{path.name}에서 청크로 만들 본문을 찾지 못했습니다.")
    return chunks


def build_catalog_chunks(
    catalog_path: Path = DEFAULT_CATALOG, *, output_path: Path | None = None
) -> list[dict]:
    catalog = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
    inputs = {catalog_path.resolve()}
    pass_ids: set[str] = set()
    chunk_ids: set[str] = set()
    chunks = []
    for item in catalog["passes"]:
        document_path = (catalog_path.parent.parent / item["document_path"]).resolve()
        metadata_path = document_path.with_name("metadata.json")
        inputs.update((document_path, metadata_path))
        metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
        pass_id = metadata["pass_id"]
        if pass_id != item["pass_id"] or pass_id in pass_ids:
            raise ValueError(f"일치하지 않거나 중복된 pass_id: {pass_id}")
        pass_ids.add(pass_id)

        markdown = document_path.read_text(encoding="utf-8-sig")
        sections = [
            (heading, text) for heading, text in split_sections(markdown, 2) if heading
        ]
        by_heading = dict(sections)
        if len(by_heading) != len(sections):
            raise ValueError(f"{document_path.name} ({pass_id}): 중복된 ## 제목")
        sources = {source["id"]: source for source in metadata["sources"]}
        if len(sources) != len(metadata["sources"]):
            raise ValueError(f"{pass_id}: 중복된 출처 ID")

        listed_headings: set[str] = set()
        for section in metadata["sections"]:
            chunk_id, heading = section["chunk_id"], section["heading"]
            if chunk_id in chunk_ids or heading in listed_headings:
                raise ValueError(f"{pass_id}: 중복된 청크 ID 또는 제목 {chunk_id}")
            if any(
                type(section[flag]) is not bool
                for flag in ("candidate_retrieval", "include_for_judgment")
            ):
                raise ValueError(
                    f"{chunk_id}: 검색과 판정 사용 여부는 불리언이어야 합니다."
                )
            chunk_ids.add(chunk_id)
            listed_headings.add(heading)
            source_ids = section["source_ids"]
            if heading not in by_heading or set(source_ids).difference(sources):
                raise ValueError(
                    f"{chunk_id}: Markdown 제목 또는 출처 참조를 찾지 못했습니다."
                )
            for rule in section.get("coverage_rules", []):
                if (
                    rule["scope_type"] not in COVERAGE_SCOPE_TYPES
                    or rule["completeness"] not in COVERAGE_COMPLETENESS
                    or not rule["source_ids"]
                    or set(rule["source_ids"]).difference(source_ids)
                ):
                    raise ValueError(
                        f"{chunk_id}: 적용 범위 규칙의 단위, 완전성 또는 출처가 올바르지 않습니다."
                    )
            text = IMAGE_LINK.sub("", by_heading[heading])
            body = "\n".join(
                line for line in text.splitlines() if not line.startswith("出典:")
            ).strip()
            if not body:
                raise ValueError(f"{chunk_id}: 본문이 비어 있습니다.")
            chunks.append(
                {
                    **section,
                    "pass_id": pass_id,
                    "pass_name": metadata["name"],
                    "document_path": relpath(document_path, BACKEND_DIR.parent),
                    "retrieved_at": metadata["retrieved_at"],
                    "sources": [sources[source_id] for source_id in source_ids],
                    "text": f"パス名：{metadata['name']}\n{heading}\n\n{body}",
                }
            )
    if not chunks:
        raise ValueError("카탈로그에서 청크로 만들 본문을 찾지 못했습니다.")
    if output_path is not None and output_path.resolve() in inputs:
        raise ValueError("출력 경로는 카탈로그 및 원본 패스 파일과 달라야 합니다.")
    return chunks


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as file:
        temp_path = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    source.add_argument("--input", type=Path, help="이전 형식의 단일 패스 Markdown")
    parser.add_argument("--output", type=Path, default=DEFAULT_CHUNK_OUTPUT)
    args = parser.parse_args()
    if args.input and args.input.resolve() == args.output.resolve():
        parser.error("입력 Markdown과 출력 JSON의 경로는 달라야 합니다.")
    try:
        chunks = (
            build_chunks(args.input)
            if args.input
            else build_catalog_chunks(args.catalog, output_path=args.output)
        )
        write_json(args.output, chunks)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"패스 청크 생성 오류: {exc}\n")
    flag = "indexable" if args.input else "candidate_retrieval"
    indexed_count = sum(chunk[flag] for chunk in chunks)
    print(f"청크 {len(chunks)}개 중 검색 색인 대상 {indexed_count}개")
    print(f"결과: {args.output.resolve()}")


if __name__ == "__main__":
    main()
