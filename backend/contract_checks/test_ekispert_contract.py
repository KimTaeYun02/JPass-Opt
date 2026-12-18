import unittest
from pathlib import Path

from playwright.async_api import async_playwright

from app.crawling.ekispert import enter_station, extract_course


class EkispertContract(unittest.IsolatedAsyncioTestCase):
    async def test_selects_exact_station_and_reads_current_course_markup(self):
        async with async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("Playwright Chromium is required for the DOM contract")
            browser = await playwright.chromium.launch(channel="chromium")
            try:
                page = await browser.new_page()
                await page.set_content("""
                    <input id="station">
                    <button data-testid="auto-complete-option">二条城前／京都市営バス</button>
                    <button data-testid="auto-complete-option"
                            onclick="document.querySelector('input').value = 'confirmed'">二条城前&#8203;</button>
                    <article data-testid="course-detail">
                      <div><p data-testid="course-detail-header-one-way-price">片道:</p><p>260円</p></div>
                      <section data-testid="course-detail-body">
                        <div data-testid="course-detail-point">
                          <p data-testid="course-detail-point-departure-time">発 23:55</p>
                          <p data-testid="course-detail-point-station-name">京都</p>
                        </div>
                        <div data-testid="course-detail-line">
                          <div data-testid="course-detail-line-name"><p>京都市営烏丸線</p></div>
                        </div>
                        <div data-testid="course-detail-point">
                          <p data-testid="course-detail-point-arrival-time">着 00:12</p>
                          <p data-testid="course-detail-point-station-name">二条城前</p>
                        </div>
                      </section>
                    </article>
                """)
                field = page.locator("#station")
                await enter_station(field, "二条城前")
                self.assertEqual(await field.input_value(), "confirmed")

                section = page.get_by_test_id("course-detail")
                result = await extract_course(section)
                self.assertEqual((result["time"], result["fee"]), (17, 260))
                self.assertEqual(result["route"][1]["station"], "二条城前")

                await section.get_by_test_id(
                    "course-detail-header-one-way-price"
                ).evaluate("label => label.nextElementSibling.remove()")
                self.assertIsNone((await extract_course(section))["fee"])

                await page.set_content("""
                    <article data-testid="course-detail">
                      <header>所要時間（１時間８分：乗車５０分）</header>
                      <section data-testid="course-detail-body">徒歩（５分）</section>
                    </article>
                """)
                self.assertEqual((await extract_course(section))["time"], 68)
                await section.locator("header").evaluate("header => header.remove()")
                self.assertIsNone((await extract_course(section))["time"])
            finally:
                await browser.close()
