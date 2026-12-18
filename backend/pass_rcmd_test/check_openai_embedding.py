"""OpenAI 임베딩 API에 일본어 샘플 하나를 보내 현재 키를 확인한다."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from openai import APIConnectionError, APIStatusError, OpenAI

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = "text-embedding-3-small"
SAMPLE_TEXT = "東京メトロ丸ノ内線 新宿御苑前から四ツ谷まで"


def main() -> int:
    load_dotenv(REPO_ROOT / ".env", override=False)
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        print("OPENAI_API_KEY가 설정되어 있지 않습니다.", file=sys.stderr)
        return 1

    model = os.getenv("OPENAI_EMBEDDING_MODEL", "").strip() or DEFAULT_MODEL
    try:
        with OpenAI(api_key=api_key, timeout=15.0, max_retries=0) as client:
            result = client.embeddings.create(model=model, input=SAMPLE_TEXT)
    except APIConnectionError:
        print("OpenAI API에 연결하지 못했습니다.", file=sys.stderr)
        return 1
    except APIStatusError as exc:
        detail = {
            401: "API 키 인증 실패",
            403: "프로젝트 또는 모델 접근 권한 없음",
            404: "모델 또는 API 경로를 찾을 수 없음",
            429: "요청 한도 초과",
        }.get(exc.status_code, "API 요청 실패")
        if exc.code == "insufficient_quota":
            detail = "사용 가능 한도 부족 (insufficient_quota)"
        print(f"{detail} (HTTP {exc.status_code})", file=sys.stderr)
        return 1

    if len(result.data) != 1 or not result.data[0].embedding:
        print("임베딩 응답에서 벡터 하나를 확인하지 못했습니다.", file=sys.stderr)
        return 1

    print(
        f"임베딩 성공 | 모델 {result.model} | "
        f"벡터 {len(result.data[0].embedding)}차원 | "
        f"입력 토큰 {result.usage.prompt_tokens}개"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
