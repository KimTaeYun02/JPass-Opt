# 동선 최적화 API

이 문서는 현재 워킹 트리의 실제 구현을 설명한다. 기본 동작은 관광지별 좌표로 근처 역을 찾고, 일차별 역 간 이동 시간을 기준으로 방문 순서를 계산한다. 별도 선택 확장인 `includeAccessWalking=true`를 보내면 관광지↔역 도보까지 합산한다. 체류 시간은 두 방식 모두 제외한다. 아래 기존 계약 설명은 옵션을 생략한 경우를 기준으로 하며, 확장 계약은 마지막 절에서 구분한다.

## 이번 변경

| 방향 | JSON 경로 | 변경 내용 |
| --- | --- | --- |
| **Input** | **`travelerAge`** | 여행 시작일 기준 만 나이. **0~120의 정수**, 생략 또는 `null` 허용. 문자열·소수·boolean은 `422`를 반환한다. 패스 자격·가격 판정에 사용할 입력이며 현재 경로 계산의 운임에는 적용하지 않는다. |
| **Output** | **`days[].legs[].route[].fare`** | 개별 승하차 구간의 엔 단위 운임. 확인된 금액은 0 이상의 정수, 확인할 수 없는 경우는 `null`이다. 도보는 `0`이다. |
| Output | `days[].legs[].fare` | 한 여정의 전체 운임. 일차별·여행 전체 `totalTransportFare`는 각 여정의 전체 운임을 합산한다. 구간을 개별 구매하는 운임과 환승·연계 운임에 차이가 나면 구간 합계와 여정 전체 금액이 달라질 수 있다. |

Google Maps를 우선 조회하고 전체 경로 또는 전체 운임을 확보하지 못하면 Ekispert로 전환한다. 최적 경로의 구간 운임이 비어 있으면 해당 승하차역을 별도로 조회해 같은 노선의 직통 운임을 채운다. 두 제공 서비스에서 금액을 확인할 수 없는 구간은 `null`로 반환한다.

예를 들어 아사쿠사에서 기치조지로 가는 여정의 전체 운임이 620엔이고 간다에서 환승한다면, `legs[].fare`에는 `620`이 들어간다. `legs[].route[]`의 긴자선과 주오선 단계에는 각각 `180`, `440`이 들어간다. 긴자선 운임을 확인할 수 없다면 그 단계만 `null`로 표시하고 여정 전체 운임은 `620`으로 반환한다.

## Endpoint

| 항목 | 값 |
| --- | --- |
| Method | `POST` |
| Path | `/api/routes/optimize` |
| Request Content-Type | `application/json` |
| Success status | `200` |
| Success Content-Type | `application/json` |
| 인증 | 현재 API에 인증 의존성이 없음 |
| 시각·요금 단위 | 일본 현지 시각 `Asia/Tokyo`, 분, 일본 엔 `JPY` |

코드 참조:

- HTTP 라우터와 예외 매핑: [routes.py](../app/api/routes.py)
- 외부 조회 공통 예외: [errors.py](../app/errors.py)
- 공통 HTTP 요청·예외 변환·JSON 파싱: [http_client.py](../app/clients/http_client.py)
- 입출력 모델·입력 검증: [route.py](../app/schemas/route.py)
- 처리 순서·응답 조립: [route_service.py](../app/services/route_service.py)
- 역 API: [heartrails.py](../app/clients/heartrails.py)
- 경로 수집·파싱: [ekispert.py](../app/crawling/ekispert.py), [parsers.py](../app/crawling/parsers.py), [browser.py](../app/crawling/browser.py)
- 고정 비용 최적화: [matrix.py](../app/optimizer/matrix.py), [optimizer.py](../app/optimizer/optimizer.py)
- 크롤링 후보·검증된 이동 구간·최적화 결과 타입: [types.py](../app/optimizer/types.py)
- 앱 등록·요청 잠금·CORS: [main.py](../app/main.py)

## JSON Schema와 실행 의미

기계가 읽을 구조는 [openapi.json](./openapi.json)의 `paths["/api/routes/optimize"].post` 및 `components.schemas`에 있다. 실행 중인 서버의 `/openapi.json`에서도 확인할 수 있다. 아래 표의 필수·nullable·기본값은 Pydantic 모델 선언을 따른다. `없음`은 해당 필드를 생략할 수 없다는 뜻이다. nullable은 JSON `null` 허용 여부다.

JSON Schema만으로 표현되지 않는 관계 검증과 계산 의미는 별도로 설명한다. JSON Schema의 기본값은 서버가 필드를 생략했을 때 적용하는 값이며, 임의의 JSON Schema 검증기가 기본값을 자동 삽입한다는 뜻은 아니다.

현재 모델은 선언되지 않은 추가 입력 필드를 무시한다. `dayCount`와 `dayIndex`는 엄격한 정수이지만, 좌표는 Pydantic `float`의 기본 변환을 사용한다. 프론트는 아래 JSON 타입대로 전달한다.

## Input Schema

### RouteRequest

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약 |
| --- | --- | --- | --- | --- | --- |
| `startDate` | string, date | 예 | 아니요 | 없음 | 정확한 `YYYY-MM-DD` 형식의 유효한 날짜 |
| `dayCount` | integer | 예 | 아니요 | 없음 | 1 이상, 엄격한 정수. 문자열·실수·boolean 불가 |
| `days` | array of DayInput | 예 | 아니요 | 없음 | 아래 관계 검증 적용 |
| `travelerAge` | integer | 아니요 | 예 | `null` | 여행 시작일 기준 만 나이 0~120세 |
| `includeAccessWalking` | boolean | 아니요 | 아니요 | `false` | 선택 확장. 엄격한 boolean, 문자열·숫자 불가 |

실행 시 추가 검증:

1. `days.length == dayCount`여야 한다.
2. `dayIndex`는 `1..dayCount`를 각각 한 번씩 포함해야 한다. 배열 입력 순서는 자유다.
3. `startDate + dayCount - 1`이 `9999-12-31`을 넘으면 거절한다.
4. 과거 날짜를 금지하는 검증과 별도의 최대 여행 일수는 없다.

### DayInput

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약 |
| --- | --- | --- | --- | --- | --- |
| `dayIndex` | integer | 예 | 아니요 | 없음 | 1 이상, 엄격한 정수. RouteRequest 관계 검증 적용 |
| `dailyStartTime` | string | 아니요 | 아니요 | `"08:00"` | 정규식 `^([01][0-9]|2[0-3]):[0-5][0-9]$` |
| `places` | array of PlaceInput | 예 | 아니요 | 없음 | 1~8개 |

일차의 날짜는 `startDate + dayIndex - 1`이다. `dailyStartTime`은 이 날짜의 일본 현지 시각으로 해석한다. 장소 입력 순서는 시작점이나 방문 순서를 고정하지 않는다.

### PlaceInput

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약 |
| --- | --- | --- | --- | --- | --- |
| `name` | string | 예 | 아니요 | 없음 | 길이 1 이상. 공백 제거 검증은 없음 |
| `location` | Location | 예 | 아니요 | 없음 | 관광지 좌표 |
| `googlePlaceId` | string | 예 | 아니요 | 없음 | 길이 1 이상, 정규식 `\S`로 공백 이외 문자 필요 |

`googlePlaceId`는 프론트가 선택한 Google 장소 ID를 전달하는 필드다. 현재 서버는 Google API로 ID의 존재나 입력 좌표와의 일치 여부를 검증하지 않고 응답에 보존한다. 동일 ID를 두 번 보낸 경우에도 각각 별도의 방문으로 유지한다.

### Location — 입력·출력 공통

| 필드 | JSON 타입 | 필수 | nullable | 기본값 | 제약 |
| --- | --- | --- | --- | --- | --- |
| `lat` | number | 예 | 아니요 | 없음 | -90 이상 90 이하 |
| `lng` | number | 예 | 아니요 | 없음 | -180 이상 180 이하 |

### Valid request JSON

이 예시는 저장소의 장소 검색 샘플에 있는 장소 정보를 사용한다. 아래 응답 예시는 역 조회 결과를 고정하여 설명하며, 외부 서비스가 항상 동일한 역 좌표를 반환한다는 뜻은 아니다.

```json
{
  "startDate": "2026-11-10",
  "dayCount": 1,
  "days": [
    {
      "dayIndex": 1,
      "dailyStartTime": "08:00",
      "places": [
        {
          "name": "Yakiniku Horumon Kokoroe",
          "location": {
            "lat": 35.339784,
            "lng": 139.4861928
          },
          "googlePlaceId": "ChIJuzw1RDFPGGARQOxZyPGB1WA"
        }
      ]
    }
  ]
}
```

## Output Schema

표의 필수는 응답 모델의 JSON Schema에서 필수인지를 뜻한다. 실제 성공 응답은 기본값과 null 필드도 포함하여 아래 필드를 모두 직렬화한다. 날짜는 `YYYY-MM-DD`, 일시는 시간대가 있는 RFC 3339 문자열이다.

### RouteResponse

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약·현재 값 |
| --- | --- | --- | --- | --- | --- |
| `startDate` | string, date | 예 | 아니요 | 없음 | 요청의 시작 날짜 |
| `dayCount` | integer | 예 | 아니요 | 없음 | 요청의 여행 일수 |
| `timezone` | string | 아니요 | 아니요 | `"Asia/Tokyo"` | 이 값만 허용 |
| `currency` | string | 아니요 | 아니요 | `"JPY"` | 이 값만 허용 |
| `dataSource` | string | 아니요 | 아니요 | `"live"` | 이 값만 허용 |
| `timingBasis` | string | 아니요 | 아니요 | `"stationTravelOnly"` | 기본 `stationTravelOnly`, 도보 확장 `placeTravelOnly` |
| `days` | array of OptimizedDay | 예 | 아니요 | 없음 | `dayIndex` 오름차순 |
| `totalTravelMinutes` | integer | 예 | 아니요 | 없음 | 0 이상, 일차별 합계 |
| `totalTransportFare` | integer | 예 | 아니요 | 없음 | 0 이상, 일차별 합계 |

`live`는 요청 시 외부 데이터를 조회한다는 뜻이다. 모든 구간을 일차 시작 시각으로 조회하는 현재 계산에서 실시간 운행 정보나 연속 시간표의 유효성을 보장하지 않는다.

### OptimizedDay

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약·의미 |
| --- | --- | --- | --- | --- | --- |
| `dayIndex` | integer | 예 | 아니요 | 없음 | 요청의 일차 |
| `date` | string, date | 예 | 아니요 | 없음 | 계산한 해당 일차 날짜 |
| `startAt` | string, date-time | 예 | 아니요 | 없음 | 날짜와 `dailyStartTime`을 결합한 시각 |
| `endAt` | string, date-time | 예 | 아니요 | 없음 | `startAt`에 구간 시간을 누적한 시각 |
| `visits` | array of Visit | 예 | 아니요 | 없음 | 최적 방문 순서. 입력 장소 수와 같음 |
| `legs` | array of Leg | 예 | 아니요 | 없음 | 연속 방문 사이의 구간. 장소가 n개이면 n-1개 |
| `totalTravelMinutes` | integer | 예 | 아니요 | 없음 | 0 이상, `legs[].durationMinutes` 합 |
| `totalTransportFare` | integer | 예 | 아니요 | 없음 | 0 이상, `legs[].fare` 합 |

### Visit

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약·의미 |
| --- | --- | --- | --- | --- | --- |
| `visitId` | string | 예 | 아니요 | 없음 | `day-{dayIndex}-place-{입력 위치}` |
| `order` | integer | 예 | 아니요 | 없음 | 1 이상. 최적 방문 순번 |
| `name` | string | 예 | 아니요 | 없음 | 입력 관광지 이름 |
| `location` | Location | 예 | 아니요 | 없음 | 입력 관광지 좌표 |
| `googlePlaceId` | string | 예 | 아니요 | 없음 | 길이 1 이상, 정규식 `\S`. 입력값 보존 |
| `station` | Station | 예 | 아니요 | 없음 | 관광지에 연결한 근처 역 |
| `estimatedArrivalAt` | string, date-time | 예 | 아니요 | 없음 | 첫 방문은 `startAt`, 이후 구간 시간 누적 |
| `estimatedDepartureAt` | string, date-time 또는 null | 아니요 | 예 | `null` | 마지막 방문만 null, 그 외에는 도착 시각과 같음 |

`visitId`의 입력 위치는 각 일차 `places`의 1부터 시작하는 인덱스다. 최적화 이후에도 ID는 원래 입력 위치를 가리킨다. 요청 간 영구 ID로 사용하지 않는다.

### Station

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약·의미 |
| --- | --- | --- | --- | --- | --- |
| `name` | string | 예 | 아니요 | 없음 | HeartRails 조회 결과의 역 이름. Visit과 Leg 모두 동일한 기준 |
| `location` | Location | 예 | 아니요 | 없음 | 역 좌표 |
| `prefecture` | string 또는 null | 아니요 | 예 | `null` | HeartRails의 도도부현 |

관광지 좌표 `Visit.location`과 역 좌표 `Visit.station.location`은 별개다. 역에는 Google Place ID가 없다. 같은 역명도 조회 노선에 따라 다른 좌표를 가질 수 있으므로 이름을 지도 좌표의 전역 고유키로 사용하지 않는다.

### Leg

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약·의미 |
| --- | --- | --- | --- | --- | --- |
| `fromVisitId` | string | 예 | 아니요 | 없음 | 출발 Visit의 ID |
| `toVisitId` | string | 예 | 아니요 | 없음 | 도착 Visit의 ID |
| `departureAt` | string, date-time | 예 | 아니요 | 없음 | 구간 출발 시각 |
| `arrivalAt` | string, date-time | 예 | 아니요 | 없음 | 구간 도착 시각 |
| `durationMinutes` | integer | 예 | 아니요 | 없음 | 0 이상, 구간 전체 소요 분 |
| `fare` | integer | 예 | 아니요 | 없음 | 0 이상, 구간 전체 엔 단위 요금 |
| `route` | array of TransportStep | 예 | 아니요 | 없음 | 이용 역·노선 순서. 동일 역 사이에는 빈 배열 |

`Leg.fare`는 여정 전체 요금이다. 개별 승하차 운임은 `TransportStep.fare`에 들어간다. polyline, 구간별 열차 출발시각, 승강장 정보는 반환하지 않는다.

### TransportStep

| 필드 | JSON 타입 / 모델 | 필수 | nullable | 기본값 | 제약·의미 |
| --- | --- | --- | --- | --- | --- |
| `fromStation` | Station | 예 | 아니요 | 없음 | 해당 이동의 출발역 |
| `toStation` | Station | 예 | 아니요 | 없음 | 해당 이동의 도착역 |
| `line` | string | 예 | 아니요 | 없음 | 경로 제공 서비스의 노선명. 도보는 `"도보"` |
| `fare` | integer | 아니요 | 예 | `null` | 엔 단위 개별 승하차 운임. 도보는 0, 미확인은 `null` |

### Valid deterministic example response JSON

위 요청에 대해 HeartRails의 첫 근처 역을 `藤沢`, 위도 `35.338882`, 경도 `139.487293`, 도도부현 `神奈川県`으로 고정했을 때의 결과다. 장소가 하나라 경로 크롤링은 없고, 시간과 요금은 0으로 결정된다.

```json
{
  "startDate": "2026-11-10",
  "dayCount": 1,
  "timezone": "Asia/Tokyo",
  "currency": "JPY",
  "dataSource": "live",
  "timingBasis": "stationTravelOnly",
  "days": [
    {
      "dayIndex": 1,
      "date": "2026-11-10",
      "startAt": "2026-11-10T08:00:00+09:00",
      "endAt": "2026-11-10T08:00:00+09:00",
      "visits": [
        {
          "visitId": "day-1-place-1",
          "order": 1,
          "name": "Yakiniku Horumon Kokoroe",
          "location": {
            "lat": 35.339784,
            "lng": 139.4861928
          },
          "googlePlaceId": "ChIJuzw1RDFPGGARQOxZyPGB1WA",
          "station": {
            "name": "藤沢",
            "location": {
              "lat": 35.338882,
              "lng": 139.487293
            },
            "prefecture": "神奈川県"
          },
          "estimatedArrivalAt": "2026-11-10T08:00:00+09:00",
          "estimatedDepartureAt": null
        }
      ],
      "legs": [],
      "totalTravelMinutes": 0,
      "totalTransportFare": 0
    }
  ],
  "totalTravelMinutes": 0,
  "totalTransportFare": 0
}
```

## Flow

1. FastAPI가 RouteRequest를 검증한다. 실패하면 외부 조회 전에 422를 반환한다.
2. 앱의 `route_lock`을 획득한다. 같은 프로세스의 다른 optimize 요청은 기다린다.
3. `days`를 `dayIndex`로 정렬하고 일차별로 순차 처리한다.
4. 일차 날짜와 일본 현지 시작 시각을 계산한다.
5. 각 관광지 좌표로 HeartRails `getStations`를 호출하여 첫 근처 역 하나를 연결하고 방문 ID를 만든다. 같은 일차에 같은 역명인데 좌표·도도부현 정보가 다른 역이 있으면 동명이역 구분 불가 오류로 중단한다.
6. 서로 다른 방문의 모든 방향 쌍을 만든다. 역명이 같은 관광지 사이는 시간 0·요금 0을 사용한다. 다른 역은 `(출발역명, 도착역명)`별로 Google Maps를 우선 조회하고, 경로·운임을 확보하지 못하면 Ekispert를 조회한다. Ekispert는 해당 일차에 페이지를 재사용한다. 장소가 하나거나 모두 같은 역이면 브라우저를 열지 않는다. 모든 조회의 출발시각은 해당 일차의 `startAt`이다.
7. `crawl_route(page, ...)`는 전달받은 페이지에서 출발시각을 페이지 시계와 결과 URL에 적용한다. 결과의 소요시간을 분으로, 운임을 엔 정수로 파싱하고 역·노선을 수집한다. 크롤러가 응답 구조·시간·요금·역·노선을 검증한 뒤 서비스가 각 역 쌍의 후보를 시간→요금→화면 결과 순서로 비교하여 한 개를 선택한다. 시간 또는 요금이 null인 후보는 다른 유효 후보가 있으면 건너뛴다. 빈 후보 배열은 경로 없음으로 422를 반환하고, 응답 형식이 잘못되었거나 모든 후보를 파싱할 수 없으면 502를 반환한다. 일차의 경로 수집이 끝나거나 오류·취소로 중단되면 브라우저와 드라이버를 정리한다.
8. 장소가 하나면 최적화 없이 단일 방문을 만든다. 둘 이상이면 방문 ID를 정점으로 Held–Karp 동적 계획법을 실행한다. 총 시간→총요금→방문 ID의 UTF-16 순서로 최적안 하나를 선택한다. 출발·도착 장소를 고정하지 않고 출발점으로 돌아오지 않는 열린 경로다.
9. 선택한 Leg의 역 이름과 좌표를 HeartRails 결과로 채운다. 관광지 근처 역은 이미 조회한 Station 객체를 재사용한다. 나머지는 Ekispert의 `(역명, 노선)`별로 HeartRails에서 노선 검색을 먼저 하고, 동일 역명의 유효 좌표가 없으면 역명 검색으로 재조회한다. 여러 후보 중 첫 유효 결과의 역 이름·좌표·도도부현을 사용한다. 노선명은 NFKC 정규화 후 `・` 앞부분으로 검색한다. 도도부현은 검색 조건이 아니다.
10. `build_day_output()`은 준비된 좌표와 최적화 결과로 외부 조회 없이 응답을 조립한다. 첫 방문 도착을 `startAt`으로 두고 선택 구간의 시간만 누적한다. 이동 시간을 더하는 과정에서 `timedelta` 또는 도착 일시의 지원 범위를 초과하면 `RouteDataError`로 처리하여 422를 반환한다. 방문의 출발시각은 도착시각과 같고 마지막은 null이다. 일차와 여행 전체의 시간·요금을 합산하여 반환한다.

```mermaid
flowchart TD
    A[POST JSON] --> B[RouteRequest 검증]
    B --> C[프로세스의 route_lock 대기]
    C --> D[dayIndex 순으로 일차 선택]
    D --> E[관광지별 HeartRails 근처 역 1개]
    E --> F[모든 방향 쌍 구성]
    F --> G[Google Maps 우선 조회, 실패 시 Ekispert]
    F --> H[동일 역 쌍은 0분 0엔]
    G --> I[역 쌍별 최단시간 후보 선택]
    H --> J[고정 방향 비용 행렬]
    I --> J
    J --> K[1곳은 바로 결정 / 2~8곳은 Held-Karp]
    K --> L[선택 경로의 역과 환승역 좌표 보완]
    L --> M[방문 순서와 누적 시각 생성]
    M --> N{다음 일차 있음?}
    N -- 예 --> D
    N -- 아니요 --> O[전체 합산 후 RouteResponse]
```

## HTTP errors

HeartRails 클라이언트·브라우저 생성 함수·경로 크롤러는 외부 호출 오류를 `app.errors`의 공통 예외로 변환한다. `browser_page()`는 Playwright 시작·브라우저 실행·페이지 생성 오류를, `crawl_route()`는 검색·추출 오류를 변환한다. 서비스의 `optimize_route`는 이 예외를 그대로 전달하고, 라우터의 `optimize`가 HTTP 상태와 고정된 공개 오류 메시지로 변환한다. 어느 일차에서든 오류가 나면 부분 성공 응답 없이 전체 요청이 실패한다.

| Status | 실제 분류·조건 | 응답 |
| --- | --- | --- |
| `422` | FastAPI/Pydantic의 입력 모델 검증 실패 | `{"detail":[...]}` 형태의 검증 오류 목록 |
| `422` | `RouteDataError`: 근처 역 없음, 동명이역 구분 불가, 외부 서비스가 빈 경로 후보 배열을 반환함, 이동 시간을 더한 도착 일시가 지원 범위를 초과함 | `{"detail":"오류 설명"}` |
| `402` | `ProviderPaymentRequiredError`: 외부 서비스의 HTTP 402, 결제 설정 오류·크레딧 소진 | `{"detail":"외부 서비스의 결제 설정 또는 크레딧을 확인해주세요."}` |
| `429` | `ProviderRateLimitError`: 외부 서비스의 HTTP 429 | `{"detail":"외부 역·경로 정보 서비스의 요청 한도를 초과했습니다. 잠시 후 다시 시도해주세요."}` |
| `502` | `ProviderError` 및 `ProviderResponseError`: 외부 연결·조회 실패, 외부 응답 형식 오류, 모든 경로 후보의 시간·요금 파싱 실패, 선택 경로의 역 좌표 없음 | `{"detail":"외부 역·경로 정보 서비스에서 정상적인 응답을 받지 못했습니다."}` |
| `504` | `ProviderTimeoutError`: Requests·Playwright 시간 초과 또는 외부 서비스의 HTTP 408·504 | `{"detail":"외부 역·경로 정보 조회 시간이 초과되었습니다."}` |

`ProviderRateLimitError`와 `ProviderTimeoutError`는 기본 `ProviderError`보다 먼저 분류한다. 외부 오류의 원문은 HTTP 응답에 그대로 포함하지 않는다. 서비스 전체의 `KeyError`, `TypeError`, `ValidationError`, 일반 `RuntimeError`를 외부 조회 오류로 바꾸는 처리는 없으며, 내부 오류는 서버 오류로 드러난다.

HeartRails 노선 조회에서 응답 형식 오류가 발생하면 역명 조회로 재시도한다. 역명 조회도 유효하지 않으면 `ProviderResponseError`를 전달한다. 연결 실패·요청 한도·시간 초과에는 이 재시도를 적용하지 않는다.

크롤러의 결과 URL 대기에서 발생한 timeout은 한 번 잡아 결과 페이지·요소 확인으로 진행하므로, 그 대기 자체가 즉시 504를 만드는 것은 아니다. 외부 응답 검증을 통과한 이후 경로 후보 선택이나 최적화에서 발생한 일반 `ValueError`는 내부 오류로 드러나며, 입력 오류인 422로 바꾸지 않는다.

브라우저와 Playwright 드라이버 종료 중 발생한 오류는 로그에 기록한다. 정리 실패가 정상 결과나 본래의 조회 오류·시간 초과·요청 취소를 덮어쓰지 않도록 원래 결과를 보존한다.

## 외부 호출·동시성·제한

일차의 관광지 수를 n, 연결된 고유 역명 수를 m으로 두면 다음과 같다.

| 작업 | 호출 수·실행 방식 |
| --- | --- |
| HeartRails 근처 역 조회 | 관광지마다 1회, 총 n회. 같은 장소도 중복 제거하지 않음 |
| 역 간 경로 수집 | 다른 역명의 모든 방향 쌍마다 1회, 총 `m × (m-1)`회. 하루 최대 56회 |
| 환승역 좌표 보완 | 선택한 경로에서 미확인 `(역명, 노선)`마다 get_stations 1회. 내부 HTTP는 노선 조회 1회와 필요 시 이름 fallback 1회 |
| Chromium·페이지 | 외부 경로 수집이 필요한 일차마다 1회 생성·종료. 해당 일차의 모든 역 쌍에서 페이지 재사용 |
| 요청·일차·경로 처리 | optimize 요청은 프로세스당 1개. 일차와 크롤링은 순차 실행 |
| 동기 HTTP | 근처 역 조회와 `find_route_stations()`의 선택 경로 좌표 조회를 `asyncio.to_thread`로 실행. `build_day_output()`은 준비된 데이터로 응답만 조립하며, 조회끼리 병렬화하지는 않음 |
| 캐시 범위 | 방향별 경로·환승역 좌표를 일차 내부에서만 재사용. 요청·일차 간 공유나 영속 저장 없음 |

HeartRails HTTP timeout은 각 요청 10초다. 크롤러에는 페이지 접속 60초, 검색 버튼 클릭 15초, 결과 URL 대기 30초 등의 개별 timeout이 있다. 잠금 대기나 API 요청 전체에 대한 별도 timeout은 없다. 위 크롤링 횟수는 브라우저의 전체 HTTP 리소스 요청 횟수가 아니다.

현재 서비스는 `headless=False`로 Chromium을 실행한다. 화면 환경이나 Xvfb, Playwright 브라우저·시스템 라이브러리가 필요하다. 실행 방법은 [backend README](../README.md)를 따른다. 기본 모드는 Google/Gemini 키를 사용하지 않는다. 도보 확장은 별도의 서버용 Google Routes 키를 사용한다.

내부 크롤러의 `departure_time`은 시간대가 포함된 필수 `datetime`이다. 서비스가 계산한 해당 일차의 `startAt`을 전달하며, 시각을 생략해 현재 시각으로 검색하는 동작은 지원하지 않는다.

계산 범위:

- 관광지 체류, 관광지↔역 접근 도보, 숙소·여행 시작점·복귀점 이동을 포함하지 않는다.
- Ekispert 역 간 경로 안의 도보 연결은 경로와 소요시간에 들어갈 수 있다.
- 각 역 쌍을 동일한 일차 시작 시각으로 조회한다. 앞 구간이 끝난 실제 누적 출발시각으로 다음 구간을 재조회하지 않는다.
- 일차는 독립적으로 최적화한다. 전날 마지막 방문과 다음 날 첫 방문을 연결하지 않는다.
- 영업시간·예약·방문 시간창·종료시각 제한은 입력받거나 계산하지 않는다.
- `dailyStartTime`에 첫 관광지를 방문한다고 가정한다. 첫 관광지까지 이동시간은 없다.
- 동일 역을 사용하는 다른 관광지도 별도 Visit로 유지하지만, 관광지 사이의 실제 도보 대신 0분·0엔 Leg를 사용한다.

## 프론트 연결

장소 검색의 `results[].response.places[]`에서 선택한 관광지를 요청에 넣을 때 Google 원본 좌표 키를 변환한다.

| 원본 장소 필드 | RouteRequest의 `days[].places[]` |
| --- | --- |
| `id` | `googlePlaceId` |
| `displayName.text` | `name` |
| `location.latitude` | `location.lat` |
| `location.longitude` | `location.lng` |

주변 추천의 `results[].recommendedPlaces[]`는 이미 `googlePlaceId`, `name`, `location.lat/lng`를 사용한다. 이 세 필드를 선택한 일차의 `places[]`에 복사하면 된다.

장소 검색은 Google 원본 응답을 담기 때문에 모든 장소에 필요한 필드가 있다고 보장하지 않는다. 선택한 결과에 ID·이름·좌표가 있는지 확인한다. 날짜·일차 배정·일일 시작시각은 프론트가 구성한다. 이 API가 장소를 날짜별로 자동 배분하지는 않는다.

결과는 `days[].visits` 순서대로 표시하고, `legs[].fromVisitId`와 `toVisitId`로 관광지를 연결한다. 지도 관광지 마커에는 `Visit.location`, 역 마커에는 `Visit.station.location`과 `TransportStep`의 역 좌표를 사용한다. 경로 좌표는 역 단위이므로 실제 도로·선로 polyline으로 해석하지 않는다.

주변 추천에 역을 넘길 때는 `Visit.station` 또는 선택한 TransportStep 역의 `name`과 `location`을 `/api/nearby/recommend` 요청의 `stations[]`로 사용한다. 주변 추천은 추가 관광지를 제안하며 기존 optimize 결과를 자동으로 수정하지 않는다. 추천 장소를 일정에 추가하면 프론트가 수정한 RouteRequest로 다시 최적화를 요청한다.

## 선택 확장: 관광지↔역 도보 포함 (2026-11-10)

이 절은 Notion의 기존 확정 입출력에 더한 선택 확장이다. 요청에 `includeAccessWalking: true`를 명시해야 적용된다. 옵션 생략·`false`는 기존 처리와 JSON 응답을 유지하며 새 선택 필드를 출력하지 않는다. 구버전 서버가 옵션을 무시해 `stationTravelOnly`를 반환하면 새 프론트는 이를 도보 포함 결과로 표시하지 않고 오류를 안내한다.

### 계산 방식과 범위

1. 관광지별 HeartRails 근처 역 행에서 이름·정확한 좌표·지역으로 중복을 제거한 뒤 최대 3곳을 비교한다. 같은 이름에 다른 좌표·지역이 섞이면 현재 이름 기반 크롤러로 구분할 수 없어 422로 중단한다.
2. Google Routes `computeRoutes`의 `WALK`로 관광지→역, 역→관광지를 각각 조회한다. 출발·도착 방향별로 실제 도보 시간이 짧은 역을 선택한다. 최근접 역의 직선거리만으로 도보 시간을 추정하지 않는다.
3. 선택된 역 사이에 같은 Google Maps·Ekispert 조회를 재사용한다. `출발 도보 + 역 간 시간 + 도착 도보`가 관광지 사이 간선 비용이 된다.
4. 같은 선택 역을 공유하는 관광지 쌍을 우선한 뒤, 나머지는 직선거리 1.2km 이하의 가까운 쌍 중 일차별 최대 12방향만 직접 도보로 비교한다. 제한된 후보에서 시간이 짧고, 동률이면 요금이 적은 경로를 채택한다.
5. 이 유향 비용 행렬에 기존 Held–Karp를 적용한다. 방문 순서는 만들어진 행렬에 대해서 최적이지만, 모든 역 조합·모든 직접 도보 경로를 탐색하는 최적화는 아니다.

관광지당 후보 3곳이면 도보 호출은 일차별 최대 `6n+12`회(8곳 60회), 역 간 크롤링은 최대 `n(n-1)`회(8곳 56회)다. 동일 좌표·동일 방향 조회는 일차 안에서 재사용하며 도보 요청 동시성은 4개다. 같은 관광지 좌표는 외부 요청 없이 0분·0m로 처리할 수 있다. 역까지 긴 도보도 총시간에 반영하지만 **관광지↔역 버스 연결은 지원하지 않는다.**

체류·고정 일정·일별 종료시각·최초 관광지까지 이동은 제외한다. 역 간 시간표는 모두 일차 시작시각의 조회 결과이며 누적 출발시각으로 재조회하지 않는다. 따라서 방문 시각은 이동만 누적한 참고값이다. 요청 전체는 잠금 획득 후 540초로 제한한다. 도보 HTTP 요청은 각각 15초이며 자동 재시도하지 않는다. 취소 시 새 대기 요청은 중단하지만 이미 실행 중인 동기 HTTP는 timeout까지 남을 수 있다.

### 추가 응답

- `timingBasis: "placeTravelOnly"`: 관광지↔역 도보 포함 이동 시간이라는 뜻이다.
- `days[].candidateSearchTruncated`: 가까운 직접 도보 후보가 12방향보다 많아 일부만 비교했는지 표시한다. `false`도 모든 역 조합·먼 관광지의 도보까지 비교했다는 뜻은 아니다.
- `legs[].segments[]`: 실제 표시 순서의 도보·역 간 이동 구간이다. 각 `durationMinutes` 합계는 해당 leg 시간과 같고, leg 합계는 일차·여행 합계와 같다.

각 segment는 다음 필드를 가진다.

| 필드 | 의미 |
| --- | --- |
| `fromPoint`, `toPoint` | `{kind: "place" 또는 "station", name, location:{lat,lng}}` |
| `mode` | `walking` 또는 `transit`. `transit`은 기존 역 간 경로 전체를 묶은 것으로 버스·지하철의 구분을 보장하지 않음 |
| `durationMinutes` | 0 이상 정수. Google 초 단위 시간은 도보 구간별 분 올림 |
| `distanceMeters` | 도보 거리(m), transit은 `null` |
| `path` | Google polyline을 검증·디코딩한 도보 좌표 배열(2~10,000점). transit은 `null` |

직접 도보 leg는 `segments` 한 개와 `route: []`다. 역을 거치면 접근 도보·역 간 transit·도착 도보 순서이며 같은 역 사이 이동은 transit 구간을 만들지 않는다. 기존 `route`는 역 간 노선·환승 상세로 유지한다. `Visit.station`은 최근접 참고 역이며 실제 구간에 선택된 출발·도착 역과 다를 수 있다. 새 프론트는 추천 입력에 `segments`와 `route`의 실제 역을 사용하며 관광지를 역으로 전달하지 않는다.

지도 도보선은 `path`를 따르고, 노선선과 역 간 도보 환승선은 기존 역 좌표 참고선이다. Google WALK는 베타 기능이므로 보도·보행로 누락 가능성을 결과 화면에 안내한다. [Google travel mode 문서](https://developers.google.com/maps/documentation/routes/reference/rest/v2/RouteTravelMode), [computeRoutes 문서](https://developers.google.com/maps/documentation/routes/compute_route_directions).

### 설정과 실패 처리

서버에만 `GOOGLE_ROUTES_API_KEY`를 추가하고 해당 프로젝트의 Routes API를 활성화한다. 이 키는 프론트의 `VITE_` 환경변수나 응답에 넣지 않는다. Places·Maps JavaScript 키의 권한을 자동 확장하거나 다른 키로 대체하지 않는다. 키의 API 제한은 Routes API, 애플리케이션 제한은 실행 서버의 고정 외부 IP에 맞춘다. `.env`를 쓰면 실제 서버가 읽는 환경 파일에 추가하고, Kubernetes에서는 Secret 등 서버 환경 주입 경로로 설정한다.

이 선택 기능의 키는 서버 시작의 필수값으로 두지 않고, 옵션이 켜진 요청에서 확인한다. Routes로 출발·도착 좌표 쌍을 보내므로 서버용 데이터 흐름에도 이 외부 서비스를 포함한다. 호출 수 제한은 일차별 제한일 뿐 전체 사용 금액 한도가 아니며, 배포 시 프로젝트의 Routes API 쿼터도 설정한다.

현재 Kubernetes의 `apply_k8s_secret.py`와 Deployment는 Places·Gemini 키 두 개만 다룬다. 이 확장을 Kubernetes에서 켜려면 운영 환경의 Secret에 Routes 키를 저장하고 Deployment의 `env[].valueFrom.secretKeyRef`로 `GOOGLE_ROUTES_API_KEY`를 추가 주입해야 한다. 루트 `.env`에만 추가하면 기존 Kubernetes 배포에는 전달되지 않는다. 이 작업에서는 클러스터·인증 정보를 변경하지 않았다.

여러 관광지 요청에서 키가 없으면 `503`으로 안전하게 안내하고 기존 모드로 자동 전환하지 않는다. 한 곳만 있는 날은 이동 구간이 없으므로 도보 조회가 필요 없다. 정상적인 빈 도보 결과는 해당 후보에서 제외하며 모든 후보 접근 도보가 없으면 422다. 정상적인 빈 역 간 결과에는 이미 구한 유효한 직접 도보를 사용할 수 있다. 인증·요청 한도·형식·연결·시간 초과 오류는 429/502/504로 전달하며 0분으로 대체하지 않는다.

자동 검증은 `backend/contract_checks/test_access_routes.py`와 `web/tests/demo-access.test.mjs`에 있다. 실제 어댑터·Vite 프록시·FastAPI·최적화 엔진을 함께 검사하지만 외부 공급자 호출은 차단·대체한다. Google WALK 실계정 호출 성공을 보증하는 테스트는 아니다.

2026-11-10 별도 실호출에서 Google WALK와 금각사→료안지 직접 도보 최적화·프론트 파싱을 확인했다. 철도 포함 검증은 테스트용 headless 크롤러의 HTTP 403으로 미완료이며, 아사쿠사의 같은 이름·다른 좌표 후보는 422로 중단됐다. 운영 전체 검증 완료를 의미하지 않는다. [실측값·검증 환경·버스 후속안](../../docs/ai/reviews/access-walking-live.md)을 참고한다.
