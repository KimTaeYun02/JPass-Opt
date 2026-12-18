import re
from datetime import datetime
from pathlib import Path
from typing import TypedDict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.crawling.parsers import parse_clock_minutes, parse_duration, parse_fee
from app.errors import (
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    provider_error_for_status,
)
from app.optimizer import quotes_from_segments
from app.optimizer.types import RouteCandidate, RoutePoint

EKISPERT_URL = "https://roote.ekispert.net/"
JAPAN_TIMEZONE = ZoneInfo("Asia/Tokyo")


class RouteSearchResult(TypedDict):
    routes: list[RouteCandidate]


def normalize_departure_time(departure_time: datetime) -> datetime:
    if departure_time.utcoffset() is None:
        raise ValueError("departure_time에는 시간대가 포함된 datetime을 전달해주세요.")
    return departure_time.astimezone(JAPAN_TIMEZONE)


async def ensure_departure_time(page: Page, departure_time: datetime) -> None:
    """결과 URL에 지정한 출발 시각이 반영되지 않았으면 수정해서 다시 연다."""
    parts = urlsplit(page.url)
    if parts.path != "/result":
        raise ProviderResponseError(
            "결과 URL을 확인하지 못해 출발 시각을 적용할 수 없습니다."
        )

    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    expected = {
        "dateTime": str(int(departure_time.timestamp())),
        "searchType": "departure",
        "isRealtime": "false",
    }
    if all(query.get(key) == value for key, value in expected.items()):
        return

    query.update(expected)
    url = urlunsplit(parts._replace(query=urlencode(query)))
    print("지정한 출발 시각으로 결과 페이지를 다시 엽니다:", departure_time.isoformat())
    response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    if response is None:
        raise ProviderError("출발 시각을 지정한 결과 페이지 접속 실패")
    if response.status != 200:
        raise provider_error_for_status(
            response.status, "출발 시각을 지정한 결과 페이지 접속 실패"
        )

    applied = dict(parse_qsl(urlsplit(page.url).query, keep_blank_values=True))
    if not all(applied.get(key) == value for key, value in expected.items()):
        raise ProviderResponseError(
            "결과 URL에 지정한 출발 시각이 적용되지 않았습니다."
        )


async def take_screenshot(
    page: Page, directory: Path | None, filename: str, *, full_page: bool = False
) -> None:
    if directory is not None:
        await page.screenshot(path=directory / filename, full_page=full_page)


async def enter_station(field: Locator, station: str) -> None:
    exact_name = re.compile(rf"^\s*{re.escape(station)}[\s\u200b]*$")
    option = field.page.get_by_test_id("auto-complete-option").filter(
        has_text=exact_name
    )
    await field.click()
    await field.fill(station)
    try:
        try:
            await option.click(timeout=4000)
        except PlaywrightTimeoutError:
            # Hydration can reset text entered in the server-rendered field.
            if await field.input_value() != station:
                await field.fill(station)
            await option.click(timeout=6000)
    except PlaywrightTimeoutError as exc:
        raise ProviderResponseError(
            f"Ekispert 자동완성에서 역을 확인할 수 없습니다: {station}"
        ) from exc


async def search_route(
    page: Page,
    departure: str,
    arrival: str,
    *,
    departure_time: datetime,
    screenshot_dir: Path | None = None,
) -> None:
    departure_time = normalize_departure_time(departure_time)
    await page.clock.set_fixed_time(departure_time)
    print("검색 출발 시각:", departure_time.isoformat())

    response = await page.goto(
        EKISPERT_URL, wait_until="domcontentloaded", timeout=60000
    )
    print("HTTP:", response.status if response else None)
    if response is None:
        raise ProviderError("페이지 접속 실패")
    if response.status != 200:
        print("페이지 접속 실패: %s", response.status if response else None)
        raise provider_error_for_status(response.status, "페이지 접속 실패")

    station_inputs = page.locator('input[placeholder="駅名・バス停名を入力"]:visible')
    departure_field = station_inputs.nth(0)
    arrival_field = station_inputs.nth(1)
    await arrival_field.wait_for(state="visible")
    inputs_cnt = await station_inputs.count()
    print("입력창 수:", inputs_cnt)
    if inputs_cnt < 2:
        raise ProviderResponseError(
            "출발/도착 입력창을 찾지 못했습니다. 입력창 수: %d" % inputs_cnt
        )
    await enter_station(departure_field, departure)
    print("출발역:", await departure_field.input_value())
    await take_screenshot(page, screenshot_dir, "step_1.png")

    await enter_station(arrival_field, arrival)
    print("도착역:", await arrival_field.input_value())
    await take_screenshot(page, screenshot_dir, "step_2.png")

    await take_screenshot(page, screenshot_dir, "before_search.png", full_page=True)
    search_button = page.locator('button[data-testid="search-button"]:visible').first
    print("검색 버튼:", await search_button.inner_text())
    await search_button.click(timeout=15000)
    print("검색 버튼 클릭 완료")
    try:
        await page.wait_for_url("**/result?**", timeout=30000)
    except PlaywrightTimeoutError:
        print("결과 페이지 이동을 확인하지 못했습니다. 결과 요소를 확인합니다.")

    await ensure_departure_time(page, departure_time)

    await page.locator('[data-testid="course-detail"]').first.wait_for(state="visible")
    print("\n===== 검색 결과 =====")
    print("URL:", page.url)
    print("Title:", await page.title())
    await take_screenshot(page, screenshot_dir, "after_search.png", full_page=True)


async def extract_line(element: Locator) -> str | None:
    line_element = element.locator('[data-testid="course-detail-line-name"]').first
    line = None
    if await line_element.count():
        name_element = line_element.locator("p").first
        if await name_element.count():
            line = (await name_element.inner_text()).strip()
        else:
            text = await line_element.inner_text()
            line = text.splitlines()[0].strip() if text.strip() else None

    if not line:
        raw = await element.inner_text()
        walk_icon = element.locator('[aria-label*="徒歩"], img[alt*="徒歩"]')
        if "徒歩" in raw or await walk_icon.count():
            line = "도보"
    return line


async def extract_course(section: Locator) -> RouteCandidate:
    """경로 하나의 소요시간, 운임, 역과 이동 노선을 추출한다."""
    await section.wait_for(state="visible")
    time_field = section.get_by_test_id("course-detail-header-total-time").first
    minutes = (
        parse_duration(await time_field.inner_text())
        if await time_field.count()
        else None
    )
    price = section.get_by_test_id("course-detail-header-one-way-price").first
    # The current header puts the amount next to the marked label.
    fee = None
    if await price.count():
        fee = parse_fee(await price.inner_text())
        if fee is None:
            fee = parse_fee(
                await price.evaluate("label => label.parentElement.innerText")
            )
    body = section.get_by_test_id("course-detail-body")
    elements = body.locator(
        '[data-testid="course-detail-point"], [data-testid="course-detail-line"]'
    )
    if minutes is None:
        points = body.get_by_test_id("course-detail-point")
        departure = points.first.get_by_test_id("course-detail-point-departure-time")
        arrival = points.last.get_by_test_id("course-detail-point-arrival-time")
        if await departure.count() == 1 and await arrival.count() == 1:
            start = parse_clock_minutes(await departure.inner_text())
            end = parse_clock_minutes(await arrival.inner_text())
            if start is not None and end is not None:
                minutes = (end - start) % (24 * 60)
    if minutes is None:
        # 시각도 없는 화면에서는 헤더의 괄호 안에 표시된 전체 소요시간을 읽는다.
        header = await section.inner_text()
        if await body.count():
            body_text = await body.inner_text()
            if body_text:
                header = header.partition(body_text)[0]
        match = re.search(
            r"[（(]\s*(\d+\s*時間(?:\s*\d+\s*分)?|\d+\s*分)\s*[：:）)]",
            header,
        )
        if match:
            minutes = parse_duration(match.group(1))

    route: list[RoutePoint] = []
    line_count = 0
    for index in range(await elements.count()):
        element = elements.nth(index)
        element_type = await element.get_attribute("data-testid")
        if element_type == "course-detail-point":
            station = await element.locator(
                '[data-testid="course-detail-point-station-name"]'
            ).first.inner_text()
            route.append({"station": station.strip(), "line": None})
        elif element_type == "course-detail-line":
            line_count += 1
            line = await extract_line(element)
            if route:
                route[-1]["line"] = line

    if line_count != max(0, len(route) - 1):
        print("WARNING: 역과 이동 구간 개수가 일치하지 않습니다.")
    return {
        "time": minutes,
        "fee": fee,
        "route": route,
    }


async def extract_route(page: Page) -> RouteSearchResult:
    """모든 검색 결과를 화면 순서대로 routes 배열에 담아 반환한다."""
    sections = page.locator('[data-testid="course-detail"]')
    await sections.first.wait_for(state="visible")
    routes: list[RouteCandidate] = []
    for index in range(await sections.count()):
        routes.append(await extract_course(sections.nth(index)))
    return {"routes": routes}


async def crawl_route(
    page: Page,
    departure: str,
    arrival: str,
    *,
    departure_time: datetime,
    screenshot_dir: Path | None = None,
) -> RouteSearchResult:
    """전달받은 페이지에서 지정한 출발 시각으로 조회한 모든 경로를 반환한다."""
    departure_time = normalize_departure_time(departure_time)
    if screenshot_dir is not None:
        screenshot_dir.mkdir(parents=True, exist_ok=True)

    try:
        try:
            await search_route(
                page,
                departure,
                arrival,
                departure_time=departure_time,
                screenshot_dir=screenshot_dir,
            )
            result = await extract_route(page)
            if not isinstance(result, dict) or not isinstance(
                result.get("routes"), list
            ):
                raise ProviderResponseError(
                    "외부 경로 정보의 응답 형식이 올바르지 않습니다."
                )
            if result["routes"]:
                try:
                    quotes_from_segments(
                        [
                            {
                                "departure": departure,
                                "arrival": arrival,
                                "routes": result["routes"],
                            }
                        ],
                        selection="fastest",
                    )
                except ValueError as exc:
                    raise ProviderResponseError(
                        "외부 경로 정보의 응답 형식이 올바르지 않습니다."
                    ) from exc
            return result
        except Exception:
            if screenshot_dir is not None:
                try:
                    await take_screenshot(
                        page, screenshot_dir, "error.png", full_page=True
                    )
                except Exception as screenshot_error:
                    print("오류 스크린샷 저장 실패:", repr(screenshot_error))
            raise
    except PlaywrightTimeoutError as exc:
        raise ProviderTimeoutError(
            "외부 경로 정보 조회 시간이 초과되었습니다."
        ) from exc
    except PlaywrightError as exc:
        raise ProviderError("외부 경로 정보 조회에 실패했습니다.") from exc
