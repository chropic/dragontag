"""Optional real-browser queue smoke; run with DRAGONTAG_BROWSER_URL set."""
import os
from urllib.parse import parse_qs, urlsplit

import pytest


@pytest.mark.skipif(not os.environ.get("DRAGONTAG_BROWSER_URL"), reason="optional local browser smoke")
def test_checkbox_title_and_reload_state_are_independent():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page()
        page.route("**/coverartarchive.org/**", lambda route: route.abort())
        page.set_viewport_size({"width": 1400, "height": 900})
        page.goto(os.environ["DRAGONTAG_BROWSER_URL"].rstrip("/") + "/queue?view=review")
        card = page.locator(".dt-review-list-item").first
        checkbox = card.locator('input[name="job_ids"]')
        title = card.locator('a[href*="job_id="]').first
        select_all = page.locator("#review-select-all")
        boxes = page.locator('input[name="job_ids"][form="review-bulk-form"]')
        select_all.check()
        assert boxes.count() == page.locator('input[name="job_ids"][form="review-bulk-form"]:checked').count()
        select_all.uncheck()
        assert not checkbox.is_checked()
        checkbox.click()
        assert parse_qs(urlsplit(page.url).query).get("view") == ["review"]
        assert checkbox.is_checked()
        page.reload()
        card = page.locator(".dt-review-list-item").first
        assert card.locator('input[name="job_ids"]').is_checked()
        title = card.locator('a[href*="job_id="]').first
        title.click()
        assert parse_qs(urlsplit(page.url).query).get("job_id")
        assert page.locator("#review-list").is_visible()
        assert page.locator("#review-inspector").is_visible()
        page.set_viewport_size({"width": 390, "height": 844})
        back = page.get_by_role("link", name="Back to review")
        assert back.is_visible()
        assert back.evaluate("(el) => el.getBoundingClientRect().width") == page.locator("#review-inspector").evaluate(
            "(el) => el.getBoundingClientRect().width"
        )
        back.click()
        assert "job_id" not in parse_qs(urlsplit(page.url).query)
        assert page.locator("#review-list").is_visible()
        assert page.locator("#review-inspector").is_hidden()
        browser.close()
