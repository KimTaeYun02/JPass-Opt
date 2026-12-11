"""Google Maps의 한국어 대중교통 경로 상세 화면을 읽는다."""

import logging
import re
from pathlib import Path
from urllib.parse import quote

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, expect
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.crawling.google_maps_parser import extract_route
from app.errors import (
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    provider_error_for_status,
)

logger = logging.getLogger(__name__)
TRANSIT_NAME = re.compile(r"^대중교통(?:\s|$)")
DETAILS_NAME = "세부정보"
DEPARTURE_NAME = "지금 출발"
TIMEOUT_MS = 45000


class GoogleMapsRouteInputError(ValueError):
    """입력 장소의 후보를 하나로 확정할 수 없다."""


def build_google_maps_url(origin: str, destination: str) -> str:
    if not origin.strip() or not destination.strip():
        raise GoogleMapsRouteInputError("출발지와 도착지를 모두 입력해주세요.")
    return (
        "https://www.google.com/maps/dir/"
        f"{quote(origin.strip(), safe='')}/{quote(destination.strip(), safe='')}?hl=ko"
    )


async def resolve_places_if_needed(page: Page, origin: str, destination: str) -> None:
    """입력창별로 일치 항목 또는 유일한 장소 후보를 선택한다."""
    choices = []
    for label, query in (("출발지", origin), ("목적지", destination)):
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


async def search_route(
    page: Page,
    origin: str,
    destination: str,
    *,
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
            maps_url, wait_until="domcontentloaded", timeout=60000
        )
        if response is None:
            raise ProviderError("Google Maps에서 응답을 받지 못했습니다.")
        if not response.ok:
            raise provider_error_for_status(response.status, "Google Maps 접속 실패")

        transit = page.get_by_role("radio", name=TRANSIT_NAME)
        await transit.wait_for(state="visible")
        await screenshot("step_0")
        await resolve_places_if_needed(page, origin, destination)
        await transit.click()
        await expect(transit).to_have_attribute("aria-checked", "true")

        details = page.get_by_role("button", name=DETAILS_NAME, exact=True)
        await details.wait_for(state="visible")
        await screenshot("step_1")
        await details.click()
        await details.wait_for(state="hidden")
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
