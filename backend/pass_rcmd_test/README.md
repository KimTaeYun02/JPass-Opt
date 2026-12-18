# 패스 추천 PoC

## 역 매칭 실행

저장소 루트에서 실행한다. Python 표준 라이브러리만 사용하며 API 키가 필요 없다.

```bash
python3 backend/pass_rcmd_test/match_stations.py
```

기본 입력은 `backend/tests/route_flow_output.json`,
`backend/railway/station20260731free.csv`,
`backend/railway/line20260618free.csv`다.
새로 시작하는 경우 동선 최적화 API 응답을 로컬의 `backend/tests/route_flow_output.json`에 저장한다.
결과는 이 폴더의 `station_match_output.json`에 저장한다.
실행 위치와 관계없이 같은 기본 경로를 사용한다.
다른 파일은 `--input`, `--stations`, `--lines`, `--output`으로 지정할 수 있다.

## 매칭 규칙

역 이름은 NFKC 정규화 후 공백을 제거해 비교한다.
검색 단위는 CSV의 `station_cd` 한 행이다.

| 이름 검색 결과 | 처리 | method |
| --- | --- | --- |
| 1행 | 해당 행으로 성공. 거리는 기록하되 실패 조건으로 쓰지 않는다. | `name_unique` |
| 2행 이상 | 이름이 일치한 행 중 좌표가 가장 가까운 한 행 선택 | `name_nearest` |
| 0행 | CSV 전체에서 좌표가 가장 가까운 한 행 선택 | `coordinate_nearest` |

좌표로 선택한 두 경우에는 거리가 **1,000m 이상이면 실패**다.
거리는 Haversine 공식으로 계산하며, 반올림 전 값으로 판정한다.
거리가 같은 행은 `station_cd` 오름차순으로 하나를 선택한다.

## 결과 읽기

출력은 입력의 `days[].legs[].route[]` 구조와 이동 순서를 유지한다.
각 구간의 `boarded_line`에 원본 `line` 값을 저장하고, `fromStation`과 `toStation`에
`station_metadata`를 추가한다. 방문지 목록 `visits`와 여행 전체 및 일차별
`totalTravelMinutes`는 출력에서 제외한다. `legs[]`의 `fromVisitId`, `toVisitId`,
`departureAt`, `arrivalAt`도 제외한다.

이 결과는 이미 정해진 이동 경로에서 관련 패스 문서를 찾기 위한 입력이다.
양쪽 역 그룹에서 공통 `line_cd`를 찾고, `line_candidates`에는 해당 노선명 문자열만 코드 순으로 저장한다.
역 매칭에 실패하거나 교집합이 비어 있으면 `[]`로 기록한다.
다음 단계에서는 `boarded_line` 원문(a1)과 `line_candidates`의 CSV 노선명(a2)을 각각 검색하고,
구간별로 찾은 패스 후보를 합집합으로 모은다. CSV 후보가 없는 구간도 원문으로 검색할 수 있다.
CSV 노선은 검색어를 보완하는 데 쓰고, 패스 적용 여부는 이후 원본 경로와 공식 문서로 판정한다.

- `status`, `method`, `nameMatchCount`, `distanceMeters`는 역 매칭 결과를 설명한다.
- `station_cd`, `station_g_cd`, `line_cd`, `line`은 선택된 CSV 역 행의 ID와 노선 코드·이름이다. CSV 노선 이름은 해당 `line_cd`로 노선 CSV에서 찾는다. 실제 이동 구간의 노선 표현은 `boarded_line`에서 확인한다.
- `reason`은 성공 시 `null`이다. 좌표로 고른 후보가 1,000m 이상 떨어져 실패하면 `distance_at_least_1000m`이다. 이때 역 ID와 노선 필드는 `null`이며, `nearestStation`에 가장 가까웠던 후보를 기록한다.

`summary`의 성공·실패 및 방식별 건수는 이동 구간 양쪽 역의 등장 횟수를 기준으로 집계한다.
`uniqueInputStations`는 원본 역 정보가 같은 경우를 한 건으로 센다.

## 패스 문서 청킹

```bash
python3 backend/pass_rcmd_test/build_pass_chunks.py
```

기본 입력은 `backend/passes/catalog.json`이고, 결과는 이 폴더의 `pass_chunks.json`이다.
다른 카탈로그는 `--catalog`, 결과 경로는 `--output`으로 지정한다.
이전 형식의 단일 Markdown은 `--input`으로 따로 읽을 수 있다.

패스별 `metadata.json`의 `sections`와 `document.md`의 `##` 제목을 연결한다.
각 청크의 `text`에 패스명과 절 제목, 본문을 담고, `chunk_id`, `pass_id`, `evidence_type`,
해당 출처의 ID와 URL은 별도 필드로 기록한다. `candidate_retrieval`이 참인 절을 검색에 사용한다.

## 패스 후보 검색 실험

```bash
backend/.venv/bin/python backend/pass_rcmd_test/run_retrieval_experiment.py
```

문서와 검색어를 `text-embedding-3-small`로 임베딩하고 로컬 Qdrant에서 코사인 유사도로 검색한다.
두 방식 모두 `station_match_output.json`의 출발역과 도착역을 검색어에 넣는다.
`a1`은 탑승 노선 원문을 사용하고, `a1_plus_a2`는 CSV 후보마다 검색을 추가한다.

`retrieval_expectations.json`에 검색 전 정한 구간별 최소 기대 후보와 근거 청크를 기록한다.
`retrieval_experiment_output.json`은 전체 청크 결과, 패스별 최고 점수, 기대 후보의 상위 3·5개 적중을 담는다.
두 방식의 상위 3·5개를 비교할 때는 패스별 최고 유사도로 정렬한다.
실제 후보 목록은 개별 검색의 상위 3개 패스를 구간별로 합친 뒤 여행 전체에서 다시 합친다.
결과를 보면 같은 후보 수에서 얼마나 더 찾았는지, 합집합의 후보가 얼마나 늘었는지 확인할 수 있다.

벡터와 Qdrant 인덱스는 `retrieval_data/`에 저장한다. 같은 입력의 벡터는 재사용되며,
`--offline`으로 캐시에 있는 벡터만 사용해 결과를 다시 만들 수 있다.

## 패스 일자별 판정과 Checker

```bash
PYTHONPATH=backend backend/.venv/bin/python backend/pass_rcmd_test/run_pass_judgment.py
```

`retrieval_experiment_output.json`에서 일정 전체의 패스별 최고 유사도를 구해 상위 5개를 고른다.
`backend/tests/route_flow_output.json`의 원본 이동 구간과 패스 전체 문서를 각각 전달한다.
`OPENAI_PASS_JUDGE_MODEL`과 `OPENAI_PASS_CHECKER_MODEL`은 `OPENAI_MODEL`이 기본이다.
`--route`와 `--retrieval`로 다른 일정과 그 일정에서 얻은 검색 결과를 지정한다.
경로 JSON 최상위의 `age`를 여행자 연령으로 사용한다. `--traveler`의 `age`를 명시하면 그 값을 우선한다.
일본을 방문하는 외국인 여행자라는 전제에서 판정·검수한다. 문서에 있는 여권 원본 제시 등 별도 이용 절차는 조건으로 남긴다.
여행일에서 요일과 주말 여부를 계산해 판정과 검수에 전달한다. 주말·평일과 지정일 이용 조건을 비교하며,
문서 확인일은 자료 갱신 기록으로 보존한다. 공휴일 여부를 별도로 확인하지 못한 경우 미확인으로 전달한다.

판정 LLM은 패스별로 일정 전체를 읽고, Checker는 패스와 날짜 조합마다 해당 날짜 결론을 검수한다.
`pass_judgment_output.json`의 `days`에는 날짜 상태, 이유와 출처, `checker` 판정이 하나씩 들어간다.
판정과 검수 프롬프트는 `reason`을 한국어로 작성하도록 요청한다. 인용 문구는 원문 언어로 표시한다.
구간별 상태와 `claims`는 일자 결론의 근거로 보존한다. 구간 노선이 적용 범위에 들어도
날짜 조건이나 여행자 자격이 미확인이라면 일자 최종 상태는 `insufficient_info`가 될 수 있다.
Checker는 `evidence_id`를 선택하고, 코드는 해당 청크의 원문 줄과 출처를 결과에 붙인다.
모순, 근거 부족 또는 중대한 누락이 있으면 한 번 수정해 검수한다. 해결되지 않으면 일자 결론을 정보 부족으로 남긴다.
검수는 로컬 문서 요약과 입력 경로를 대조하며, 비용 비교는 별도 단계다.
구조화 응답은 `judgment_data/`에 저장한다. `--offline`은 캐시에서만 응답을 읽는다.

스크립트, 이 문서, 검색 기대값을 버전 관리한다. 로컬 경로 입력과 실행 결과, 벡터, 캐시는 Git에서 제외한다.
