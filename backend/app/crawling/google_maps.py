"""Google Maps의 일본어 대중교통 경로 상세 화면을 읽는다."""

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, expect
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.crawling.browser import browser_page
from app.crawling.google_maps_parser import extract_route
from app.errors import (
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    provider_error_for_status,
)

logger = logging.getLogger(__name__)
TRANSIT_NAME = re.compile(r"^公共交通機関(?:\s|$)")
DETAILS_NAME = "詳細"
DEPARTURE_NAME = "すぐに出発"
TIMEOUT_MS = 12000
JAPAN_TIMEZONE = ZoneInfo("Asia/Tokyo")


class GoogleMapsRouteInputError(ValueError):
    """입력 장소의 후보를 하나로 확정할 수 없다."""


class GoogleMapsAccessError(ProviderError):
    """Google Maps가 경로 조회 접근을 제한했다."""


def build_google_maps_url(origin: str, destination: str) -> str:
    if not origin.strip() or not destination.strip():
        raise GoogleMapsRouteInputError("출발지와 도착지를 모두 입력해주세요.")
    return (
        "https://www.google.com/maps/dir/"
        f"{quote(origin.strip(), safe='')}/{quote(destination.strip(), safe='')}?hl=ja"
    )


async def resolve_places_if_needed(page: Page, origin: str, destination: str) -> None:
    """입력창별로 일치 항목 또는 유일한 장소 후보를 선택한다."""
    choices = []
    for label, query in (("出発地", origin), ("目的地", destination)):
        field = page.get_by_role("textbox", name=re.compile(r"^" + label + r"(?:\s|$)"))
        rows = page.get_by_role("combobox").filter(has=field).get_by_role("row")
        choices.append((label, query, rows))
    ready = page.get_by_role("button", name=DEPARTURE_NAME, exact=True).or_(
        page.get_by_role("button", name=DETAILS_NAME, exact=True)
    )
    pending = choices[0][2].first.or_(choices[1][2].first).or_(ready)
    for _ in range(len(choices) + 1):
        await pending.first.wait_for(state="visible", timeout=TIMEOUT_MS)
        for label, query, rows in choices:
            count = await rows.count()
            if not count:
                continue
            matches = rows.filter(
                has_text=re.compile(r"^" + re.escape(query.strip()) + r"(?:\s|$)")
            )
            if await matches.count() == 1:
                selected = matches
            elif count == 1:
                selected = rows
            else:
                raise GoogleMapsRouteInputError(
                    f"{label} 후보가 여러 개입니다. 더 구체적인 장소명이나 주소를 입력해주세요."
                )
            await selected.click()
            await selected.wait_for(state="hidden", timeout=TIMEOUT_MS)
            break
        else:
            return
    raise GoogleMapsRouteInputError("출발지 또는 도착지 후보를 확정할 수 없습니다.")


async def set_departure(page: Page, departure_time: datetime) -> None:
    local = departure_time.astimezone(JAPAN_TIMEZONE)
    today = datetime.now(JAPAN_TIMEZONE).date()

    main = page.get_by_role("main")
    await main.get_by_role("button", name=DEPARTURE_NAME, exact=True).click()
    await page.get_by_role("menuitemradio", name="出発時刻", exact=True).click()
    date_button = main.get_by_role("button", name=re.compile(r"^\d+月\d+日\(.\)$"))
    # 인접 월의 날짜도 달력에 포함될 수 있으므로 해당 월을 먼저 표시한다.
    if local.date() != today:
        await date_button.click()
        grid = page.get_by_role("grid")
        month_offset = (local.year - today.year) * 12 + local.month - today.month
        for _ in range(month_offset):
            await page.locator("button.goog-date-picker-nextMonth:visible").click()
        await grid.get_by_role(
            "gridcell", name=f"{local.day} {local.month}月", exact=True
        ).click()
    await expect(date_button).to_have_text(
        re.compile(rf"^{local.month}月{local.day}日\("), timeout=TIMEOUT_MS
    )

    field = main.locator('input[name="transit-time"]')
    await field.fill(f"{local.hour}:{local.minute:02d}")
    await field.press("Enter")
    await field.press("Tab")
    await expect(field).to_have_value(
        re.compile(rf"^0?{local.hour}:{local.minute:02d}$"), timeout=TIMEOUT_MS
    )
    # 지도는 화면의 현지 시각을 UTC 필드에 그대로 직렬화하는 경우가 있다.
    minute = local.replace(second=0, microsecond=0)
    timestamps = f"{int(minute.timestamp())}|{int(minute.replace(tzinfo=timezone.utc).timestamp())}"
    await page.wait_for_url(
        re.compile(rf"!8j(?:{timestamps})(?=[!?#&/]|$)"), timeout=TIMEOUT_MS
    )


async def search_route(
    page: Page,
    origin: str,
    destination: str,
    *,
    departure_time: datetime | None = None,
    screenshot_dir: Path | None = None,
) -> dict:
    """경로를 조회한다. 스크린샷은 수동 테스트에서 디렉토리를 지정한 경우만 저장한다."""

    async def screenshot(name: str) -> None:
        if screenshot_dir is not None:
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=screenshot_dir / f"{name}.png", full_page=True)

    maps_url = build_google_maps_url(origin, destination)
    page.set_default_timeout(TIMEOUT_MS)
    try:
        response = await page.goto(
            maps_url, wait_until="domcontentloaded", timeout=TIMEOUT_MS
        )
        if response is None:
            raise ProviderError("Google Maps에서 응답을 받지 못했습니다.")
        if response.status in (403, 429):
            raise GoogleMapsAccessError(
                f"Google Maps 접근 제한 (HTTP {response.status})"
            )
        if not response.ok:
            raise provider_error_for_status(response.status, "Google Maps 접속 실패")

        transit = page.get_by_role("radio", name=TRANSIT_NAME)
        await transit.wait_for(state="visible")
        await screenshot("step_0")
        await resolve_places_if_needed(page, origin, destination)
        await transit.click()
        await expect(transit).to_have_attribute(
            "aria-checked", "true", timeout=TIMEOUT_MS
        )
        if departure_time is not None:
            await set_departure(page, departure_time)

        details = page.get_by_role("button", name=DETAILS_NAME, exact=True).first
        await details.wait_for(state="visible")
        await screenshot("step_1")
        await details.press("Enter")
        region = page.get_by_role("region").filter(
            has=page.locator('[data-group-id^="transit_group_"]')
        )
        await region.get_by_role("heading", level=1).wait_for(state="visible")
        await screenshot("step_2")
        html = await region.inner_html()
    except PlaywrightTimeoutError as exc:
        raise ProviderTimeoutError(
            "Google Maps 경로 조회 시간이 초과되었습니다."
        ) from exc
    except PlaywrightError as exc:
        raise ProviderError("Google Maps 경로 조회에 실패했습니다.") from exc

    try:
        return extract_route(html, source_url=page.url)
    except ValueError as exc:
        logger.warning("Google Maps 경로 응답 파싱 실패: %s", exc)
        raise ProviderResponseError(
            "Google Maps 경로 응답을 해석하지 못했습니다."
        ) from exc


async def crawl_google_route(
    origin: str,
    destination: str,
    *,
    departure_time: datetime,
    headless: bool,
    line: str | None = None,
) -> dict:
    if (
        departure_time.astimezone(JAPAN_TIMEZONE).date()
        < datetime.now(JAPAN_TIMEZONE).date()
    ):
        raise GoogleMapsRouteInputError(
            "Google Maps에서 과거 출발일을 조회할 수 없습니다."
        )

    def query(station: str) -> str:
        # 같은 역 이름의 해외 장소가 자동 선택되지 않도록 국가를 지정한다.
        name = station if station.endswith("駅") else station + "駅"
        return " ".join(part for part in (name, line, "日本") if part)

    async with browser_page(headless=headless, locale="ja-JP") as page:
        return await search_route(
            page, query(origin), query(destination), departure_time=departure_time
        )
