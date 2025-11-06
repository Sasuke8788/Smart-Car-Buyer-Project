import re
from abc import ABC, abstractmethod
from typing import Dict, List, Optional

from lxml import html
from playwright.async_api import Page, async_playwright


async def block_unnecessary_resources(route):
    """Speed up by blocking heavy assets. Don't crash if routing fails."""
    try:
        if route.request.resource_type in ("image", "stylesheet", "font", "media"):
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        try:
            await route.continue_()
        except Exception:
            pass


class WebsiteInterface(ABC):
    """Abstract base for website scrapers."""

    def __init__(self):
        self.base_url = ""
        self.url = ""
        self.filters: Dict[str, str] = {}

    @abstractmethod
    def get_filters_info(self) -> str:
        pass

    @abstractmethod
    async def crawl(self) -> List[Dict[str, str]]:
        pass

    @abstractmethod
    async def crawl_listing(self, listing_url: str) -> str:
        pass

    @abstractmethod
    def set_filters_from_llm_response(self, llm_response: str):
        pass


class CardekhoInterface(WebsiteInterface):
    """Scraper for Cardekho used cars."""

    def __init__(self):
        super().__init__()
        self.base_url = "https://www.cardekho.com"
        self.url = f"{self.base_url}/used-cars"

    def get_filters_info(self) -> str:
        return (
            "Extract filters in key: value format (one per line). Keys:\n"
            "- city (e.g., Pune)\n"
            "- Budget (e.g., 1000000)\n"
            "- Brand + Model (e.g., Honda City)\n"
            "- Body Type (e.g., Sedan)\n"
            "- Fuel Type (e.g., Petrol)\n"
            "- Transmission (e.g., Manual)\n"
            "- Ownership (e.g., First Owner)\n"
            "- Model Year (e.g., 2020+)\n"
            "- Seats (e.g., 5 Seater)\n"
        )

    def set_filters_from_llm_response(self, llm_response: str):
        self.filters = {}
        for line in llm_response.strip().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                self.filters[k.strip()] = v.strip()

    async def _handle_city_selection(self, page: Page):
        """Handle city popup or auto-redirect to city page."""
        city = (self.filters.get("city") or "Pune").strip().title()
        try:
            # If popup shows
            await page.wait_for_selector("text=What is your location?", timeout=5000)
            # Some variants have a search input
            search = page.locator("input[placeholder*='Search city']")
            if await search.count():
                await search.fill(city)
                await page.wait_for_timeout(500)
                await page.locator("li", has_text=city).first.click()
            else:
                # Fallback: clickable city list item
                await page.get_by_role("listitem").filter(has_text=city).first.click()
            await page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            # No popup is fine; the site may already auto-redirect by geo
            pass

        # If the site redirected to a city-specific URL like .../used-cars+in+pune, capture it
        current_url = page.url
        if "used-cars" in current_url and "+in+" in current_url:
            self.url = current_url

    async def _click_filter(self, page: Page, text: str):
        loc = page.locator("label", has_text=re.compile(fr"^{re.escape(text)}$", re.I)).first
        await loc.click()
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            await page.wait_for_timeout(800)

    def _budget_label(self, value: str) -> Optional[str]:
        """Map budget (INR) to Cardekho bucket label."""
        try:
            amt = int(re.sub(r"[^\d]", "", value))
        except Exception:
            return None
        if amt <= 0:
            return None
        lakhs = amt / 100000.0
        if lakhs <= 2:
            return "Under ₹2 Lakh"
        if lakhs <= 3:
            return "₹2 - ₹3 Lakh"
        if lakhs <= 5:
            return "₹3 - ₹5 Lakh"
        if lakhs <= 8:
            return "₹5 - ₹8 Lakh"
        if lakhs <= 10:
            return "₹8 - ₹10 Lakh"
        return "Above ₹10 Lakh"

    async def _apply_filters(self, page: Page):
        order = ["Budget", "Body Type", "Brand + Model", "Model Year", "Fuel Type", "Transmission", "Ownership", "Seats"]
        for k in order:
            v = self.filters.get(k)
            if not v:
                continue
            try:
                if k == "Budget":
                    label = self._budget_label(v)
                    if label:
                        await self._click_filter(page, label)
                elif k == "Brand + Model":
                    parts = v.split()
                    if len(parts) >= 2:
                        brand = " ".join(parts[:-1])
                        model = parts[-1]
                        try:
                            await self._click_filter(page, brand)
                        except Exception:
                            pass
                        try:
                            await self._click_filter(page, model)
                        except Exception:
                            pass
                    else:
                        await self._click_filter(page, v)
                else:
                    await self._click_filter(page, v)
            except Exception:
                # If a specific label isn't present, skip silently
                pass

        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass

    async def crawl(self) -> List[Dict[str, str]]:
        """Open search page, ensure city and filters, then scrape results."""
        listings: List[Dict[str, str]] = []
        browser = context = page = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()
                page = await context.new_page()
                await page.route("**/*", block_unnecessary_resources)

                await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)
                await self._handle_city_selection(page)

                # Update url if redirected
                if page.url != self.url:
                    self.url = page.url

                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass

                await self._apply_filters(page)

                # Parse current HTML
                tree = html.fromstring(await page.content())

                # Robust container selection
                items = tree.xpath('//div[contains(@class,"holder")][.//a[contains(@class,"carName")]]')
                for i, item in enumerate(items):
                    title_a = item.xpath('.//div[contains(@class,"title")]/a')
                    price_sp = item.xpath('.//span[contains(@class,"price")]')
                    if not title_a or not price_sp:
                        continue
                    title = title_a[0].text_content().strip()
                    price = price_sp[0].text_content().strip()
                    href = title_a[0].get("href") or ""
                    url = href if href.startswith("http") else self.base_url + href

                    mileage = "N/A"
                    detail_texts = item.xpath('.//div[contains(@class,"truncate")]//span//text()')
                    for d in detail_texts:
                        if re.search(r"\b\d[\d,.\s]*\s*km\b", d, re.I):
                            mileage = re.sub(r"\s+", " ", d).strip()
                            break

                    listings.append({
                        "id": f"Cardekho_{i}",
                        "title": title,
                        "price": price,
                        "mileage": mileage,
                        "url": url
                    })

        except Exception:
            # On any fatal failure, return what we have (likely empty)
            return listings
        finally:
            try:
                if context:
                    await context.close()
            finally:
                if browser:
                    await browser.close()

        return listings

    async def crawl_listing(self, listing_url: str) -> str:
        """Open a listing page and extract Key Specifications + Overview if present."""
        browser = context = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()
                page = await context.new_page()
                await page.route("**/*", block_unnecessary_resources)

                await page.goto(listing_url, wait_until="domcontentloaded", timeout=60000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass

                tree = html.fromstring(await page.content())

                # Key specs
                specs_text = "**Key Specifications:**\n"
                spec_items = tree.xpath('//div[@id="keySpecsContainer"]//li')
                for li in spec_items:
                    t = " ".join(li.xpath(".//text()")).strip()
                    if t:
                        specs_text += f"- {t}\n"

                # Overview (if exists)
                overview_text = "\n**Vehicle Overview:**\n"
                overview_items = tree.xpath('//div[@id="overview"]//li//div[1] | //div[@id="overview"]//li')
                out_count = 0
                for it in overview_items:
                    t = " ".join(it.xpath(".//text()")).strip()
                    if t:
                        overview_text += f"- {t}\n"
                        out_count += 1

                # If nothing meaningful, return a fallback
                if len(specs_text.strip()) <= len("**Key Specifications:**"):
                    return "No detailed specs available."
                return specs_text + (overview_text if out_count else "")
        except Exception:
            return "Could not fetch details for this listing."
        finally:
            try:
                if context:
                    await context.close()
            finally:
                if browser:
                    await browser.close()
