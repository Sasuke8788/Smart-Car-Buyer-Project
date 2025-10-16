# scrapers/carwale_interface.py
import asyncio
import re
from abc import ABC, abstractmethod
from typing import Dict, List, Optional
from lxml import html
from playwright.async_api import Page, async_playwright, TimeoutError as PWTimeoutError

async def block_unnecessary_resources(route):
    """Blocks images, stylesheets, and fonts to speed up scraping."""
    if route.request.resource_type in ["image", "stylesheet", "font"]:
        await route.abort()
    else:
        await route.continue_()

class WebsiteInterface(ABC):
    def __init__(self):
        self.base_url = ""
        self.url = ""
        self.filters: Dict[str, str] = {}

    @abstractmethod
    def get_filters_info(self) -> str:
        pass

    @abstractmethod
    async def crawl(self) -> Optional[List[Dict[str, str]]]:
        pass

    @abstractmethod
    def set_filters_from_llm_response(self, llm_response: str):
        pass

    @abstractmethod
    async def crawl_listing(self, listing_url: str) -> str:
        pass

class CarWaleInterface(WebsiteInterface):
    def __init__(self):
        super().__init__()
        self.base_url = "https://www.carwale.com"
        self.url = f"{self.base_url}/used/cars-in-pune/"
        self.default_wait = 20000  # ms

    def get_filters_info(self) -> str:
        return """You are an assistant that extracts car requirements into a key-value format.
        Format: key: value (one per line)
        Keys:
        - city (pune)
        - Budget (max price, e.g., 1200000 for 12 Lakhs)
        - Make / Model (e.g., Honda City)
        - Car Age (max year, e.g., 9 for "9 Year")
        - Kilometer (max kms, e.g., 81 for "81 K kms")
        - Fuel (Petrol)
        - Transmission (Manual)
        - Owners (First Owner)
        - Body Type (Sedan)
        - Colours (White)
        """

    # -------------------------
    # Helper DOM / UI methods
    # -------------------------
    async def _safe_click(self, page: Page, locator, timeout: int = None):
        """Try clicking with a few fallbacks to handle overlays/animations."""
        try:
            await locator.scroll_into_view_if_needed()
            await locator.wait_for(state="visible", timeout=timeout or self.default_wait)
            await locator.click(timeout=timeout or self.default_wait)
            return True
        except Exception:
            try:
                # Try JS click
                await page.evaluate("(el) => el.click()", locator)
                return True
            except Exception:
                return False

    async def _open_panel_by_header(self, page: Page, header_text: str):
        """
        Ensures that the filter accordion panel with header_text is expanded.
        Handles different DOM arrangements by searching for header text in h3/h4/label.
        """
        # Look for header node
        header_selectors = [
            f"//h3[normalize-space(.)='{header_text}']",
            f"//h4[normalize-space(.)='{header_text}']",
            f"//label[normalize-space(.)='{header_text}']"
        ]
        for sel in header_selectors:
            try:
                header = page.locator(f"xpath={sel}")
                if await header.count() == 0:
                    continue
                # Parent or ancestor may have class indicating collapsed state; click header to toggle
                # If a clickable element inside header exists, click that
                clickable = header.locator("xpath=./ancestor::button[1] | ./button[1] | ./..")
                if await clickable.count() > 0:
                    try:
                        await self._safe_click(page, clickable.first, timeout=3000)
                    except Exception:
                        pass
                else:
                    # fallback: click header itself
                    await self._safe_click(page, header.first, timeout=3000)
                # small wait for animation
                await page.wait_for_timeout(400)
                return True
            except Exception:
                continue
        return False

    async def _find_and_click_checkbox(self, page: Page, option_text: str, panel_header_text: Optional[str] = None) -> bool:
        """
        Finds a checkbox / label with exact visible text option_text inside the panel specified (if given),
        otherwise searches globally. Uses normalized-space equals match for robust matching.
        """
        # Option inside panel (if panel header provided)
        search_xpaths = []
        if panel_header_text:
            search_xpaths.append(
                f"//h3[normalize-space(.)='{panel_header_text}']/ancestor::section[1]//label[normalize-space(.)='{option_text}']"
            )
            search_xpaths.append(
                f"//h3[normalize-space(.)='{panel_header_text}']/ancestor::div[1]//label[normalize-space(.)='{option_text}']"
            )
        # fallback global searches
        search_xpaths += [
            f"//label[normalize-space(.)='{option_text}']",
            f"//li[normalize-space(.)='{option_text}']",
            f"//span[normalize-space(.)='{option_text}']",
        ]

        for xp in search_xpaths:
            loc = page.locator(f"xpath={xp}")
            try:
                if await loc.count() > 0:
                    # click the label/parent to toggle the checkbox/radio
                    await self._safe_click(page, loc.first)
                    # Wait for the page to update (either network or small timeout)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=12000)
                    except PWTimeoutError:
                        await page.wait_for_timeout(800)  # fallback short wait
                    return True
            except Exception:
                continue
        return False

    # -------------------------
    # Filter mappings
    # -------------------------
    def _budget_label_for_value(self, budget_int: int) -> str:
        # Map numeric (rupee) budget to visible label as seen on CarWale's UI
        if budget_int <= 300000: return "Below ₹ 3 Lakh"
        if budget_int <= 500000: return "₹ 3-5 Lakh"
        if budget_int <= 800000: return "₹ 5-8 Lakh"
        if budget_int <= 1200000: return "₹ 8-12 Lakh"
        if budget_int <= 2000000: return "₹ 12-20 Lakh"
        return "Above ₹ 20 Lakh"

    def _car_age_label_for_value(self, years: int) -> str:
        # Example mapping: user gives 5 -> choose "5 Year" or "Below 5 Year" depending on labels
        # We'll return the most common label text
        if years <= 1: return "1 Year"
        if years <= 3: return "3 Year"
        if years <= 5: return "5 Year"
        if years <= 9: return "9 Year"
        return "Above 9 Year"

    def _kilometer_label_for_value(self, kms: int) -> str:
        # Example mapping: many sites show "Below 20 K kms", "Below 50 K kms", "Below 81 K kms", etc.
        if kms <= 20000: return "Below 20 K kms"
        if kms <= 50000: return "Below 50 K kms"
        if kms <= 80000: return "Below 81 K kms"
        if kms <= 100000: return "Below 1,00,000 kms"
        return "Above 1,00,000 kms"

    # -------------------------
    # Applying filters
    # -------------------------
    async def apply_filters(self, page: Page):
        print("Applying filters with accordion handling...")

        # Budget
        if "Budget" in self.filters and self.filters["Budget"]:
            try:
                budget_val = int(self.filters["Budget"])
                budget_label = self._budget_label_for_value(budget_val)
                await self._open_panel_by_header(page, "Budget (Lakh)")
                clicked = await self._find_and_click_checkbox(page, budget_label, panel_header_text="Budget (Lakh)")
                print(f"Budget -> {budget_label}: clicked={clicked}")
            except Exception as e:
                print("Budget mapping/apply error:", e)

        # Make / Model - search box
        if "Make / Model" in self.filters and self.filters["Make / Model"]:
            try:
                q = self.filters["Make / Model"]
                # attempt to find the make/model search input by placeholder / aria-label patterns
                search_inputs = [
                    "input[placeholder='Search Make / Model']",
                    "input[placeholder*='Search']",
                    "xpath=//input[contains(@placeholder, 'Make') or contains(@placeholder, 'Model') or contains(@aria-label,'Make')]"
                ]
                for sel in search_inputs:
                    try:
                        inp = page.locator(sel)
                        if await inp.count() == 0:
                            continue
                        await inp.fill(q)
                        # Wait for suggestions list and pick the first matching suggestion
                        # commonly the suggestions appear in a UL under the input
                        await page.wait_for_timeout(600)  # allow suggestions to appear
                        # prefer a suggestion element if present
                        suggestion = page.locator("//ul//li[contains(., '" + q.split()[0] + "')]").first
                        if await suggestion.count() > 0:
                            await self._safe_click(page, suggestion)
                        else:
                            # fallback: press Enter
                            await inp.press("Enter")
                        try:
                            await page.wait_for_load_state("networkidle", timeout=12000)
                        except PWTimeoutError:
                            await page.wait_for_timeout(800)
                        print(f"Applied Make / Model filter: {q}")
                        break
                    except Exception:
                        continue
            except Exception as e:
                print("Make/Model apply error:", e)

        # Car Age
        if "Car Age" in self.filters and self.filters["Car Age"]:
            try:
                years = int(re.sub(r"[^\d]", "", self.filters["Car Age"]))
                label = self._car_age_label_for_value(years)
                await self._open_panel_by_header(page, "Car Age")
                clicked = await self._find_and_click_checkbox(page, label, panel_header_text="Car Age")
                print(f"Car Age -> {label}: clicked={clicked}")
            except Exception as e:
                print("Car Age apply error:", e)

        # Kilometer
        if "Kilometer" in self.filters and self.filters["Kilometer"]:
            try:
                kms = int(re.sub(r"[^\d]", "", self.filters["Kilometer"]))
                label = self._kilometer_label_for_value(kms)
                await self._open_panel_by_header(page, "Kilometer")
                clicked = await self._find_and_click_checkbox(page, label, panel_header_text="Kilometer")
                print(f"Kilometer -> {label}: clicked={clicked}")
            except Exception as e:
                print("Kilometer apply error:", e)

        # Fuel / Transmission / Owners / Body Type / Colours
        other_filters = {
            "Fuel": "Fuel",
            "Transmission": "Transmission",
            "Owners": "Owners",
            "Body Type": "Body Type",
            "Colours": "Colours"
        }
        for key, panel in other_filters.items():
            if key in self.filters and self.filters[key]:
                try:
                    await self._open_panel_by_header(page, panel)
                    # exact match attempt first
                    val = self.filters[key]
                    clicked = await self._find_and_click_checkbox(page, val, panel_header_text=panel)
                    print(f"{key} -> {val}: clicked={clicked}")
                except Exception as e:
                    print(f"Could not apply {key} filter. Error: {e}")

    # -------------------------
    # Scrape listings
    # -------------------------
    async def _extract_listings_from_page(self, page: Page) -> List[Dict[str, str]]:
        # Wait for listing cards
        try:
            await page.locator('div[data-qa="gallery-used-car-listing-card"]').first.wait_for(timeout=self.default_wait)
        except Exception:
            # fallback: wait a bit and continue
            await page.wait_for_timeout(1200)

        tree = html.fromstring(await page.content())
        items = tree.xpath('//div[@data-qa="gallery-used-car-listing-card"]')
        results = []
        for i, item in enumerate(items):
            try:
                title_el = item.xpath('.//a[contains(@class, "o-brXWGL")]')
                price_el = item.xpath('.//span[contains(@class, "o-eemiLE")]')
                url_el = item.xpath('.//a[contains(@class, "o-brXWGL")]/@href')
                details_el = item.xpath('.//div[contains(@class, "o-fznJEv")]/span | .//div[contains(@class, "o-fznJEv")]//li')
                location_el = item.xpath('.//span[contains(@class,"o-location")]') or item.xpath('.//div[contains(@class,"o-location")]//text()')

                if not (title_el and url_el):
                    continue

                title = title_el[0].text_content().strip()
                url = self.base_url + url_el[0]
                price = price_el[0].text_content().strip() if price_el else "N/A"
                details_text = " | ".join([d.text_content().strip() for d in details_el if d.text_content().strip()])
                # attempt to extract mileage and year
                mileage = "N/A"
                year = "N/A"
                owner = "N/A"
                fuel = "N/A"
                transmission = "N/A"
                # mileage pattern
                m = re.search(r'([\d,]+\s*km)', details_text)
                if m:
                    mileage = m.group(1)
                y = re.search(r'(\b20\d{2}\b|\b19\d{2}\b)', details_text)
                if y:
                    year = y.group(1)
                # try simple heuristics for fuel/trans
                if "Petrol" in details_text or "Diesel" in details_text or "Hybrid" in details_text or "CNG" in details_text:
                    for f in ["Petrol","Diesel","Hybrid","CNG","Electric"]:
                        if f in details_text:
                            fuel = f
                            break
                if "Manual" in details_text or "Automatic" in details_text:
                    transmission = "Manual" if "Manual" in details_text else "Automatic"
                # owner heuristics
                o = re.search(r'(\d+)(st|nd|rd|th)\s+Owner', details_text, flags=re.I)
                if o:
                    owner = o.group(0)

                results.append({
                    "title": title,
                    "price": price,
                    "mileage": mileage,
                    "year": year,
                    "owner": owner,
                    "fuel": fuel,
                    "transmission": transmission,
                    "details_text": details_text,
                    "url": url
                })
            except Exception:
                continue
        return results

    async def crawl(self, max_results: int = 200) -> Optional[List[Dict[str, str]]]:
        listings: List[Dict[str, str]] = []
        browser = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()
                page = await context.new_page()
                await page.route("**/*", block_unnecessary_resources)

                print(f"Navigating to CarWale Pune: {self.url}")
                await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)

                # Dismiss common popups (try several selectors)
                popup_selectors = [
                    'button[aria-label="close"]',
                    'button[class*="close"]',
                    'span._30O-5F',  # from earlier observation
                    "//button[contains(., 'No Thanks') or contains(., 'Not Now') or contains(., 'Close')]"
                ]
                for sel in popup_selectors:
                    try:
                        loc = page.locator(sel)
                        if await loc.count() > 0:
                            await self._safe_click(page, loc.first, timeout=3000)
                            await page.wait_for_timeout(400)
                    except Exception:
                        pass

                # Apply filters
                await self.apply_filters(page)

                # After applying, give the page a chance to load results
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except PWTimeoutError:
                    await page.wait_for_timeout(800)

                # Some listing pages use infinite scroll or "load more" pagination.
                # We'll try to collect listings page by page until exhausted or max_results reached.
                page_index = 1
                while len(listings) < max_results:
                    print(f"Scraping page {page_index} (collected {len(listings)} so far)...")
                    # ensure cards are visible
                    await page.wait_for_timeout(800)
                    page_results = await self._extract_listings_from_page(page)
                    # add only new listings by URL to avoid duplicates
                    existing_urls = {l["url"] for l in listings}
                    new = [r for r in page_results if r["url"] not in existing_urls]
                    listings.extend(new)
                    print(f"  extracted {len(new)} new listings from page {page_index}.")

                    # If we have enough, break
                    if len(listings) >= max_results:
                        break

                    # Try to click a "Next" or "Load more" button
                    next_selectors = [
                        "a[rel='next']",
                        "//a[contains(., 'Next') or contains(., '›') or contains(., '→')]",
                        "//button[contains(., 'Load more') or contains(., 'Show more')]"
                    ]
                    clicked_next = False
                    for sel in next_selectors:
                        try:
                            nxt = page.locator(sel)
                            if await nxt.count() > 0:
                                await self._safe_click(page, nxt.first)
                                try:
                                    await page.wait_for_load_state("networkidle", timeout=12000)
                                except PWTimeoutError:
                                    await page.wait_for_timeout(800)
                                clicked_next = True
                                page_index += 1
                                break
                        except Exception:
                            continue

                    if not clicked_next:
                        # attempt scroll to bottom to load lazy content; if no new items appear, break
                        prev_count = len(listings)
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await page.wait_for_timeout(1200)
                        # re-extract
                        more_results = await self._extract_listings_from_page(page)
                        more_new = [r for r in more_results if r["url"] not in existing_urls]
                        if not more_new or len(listings) == prev_count:
                            print("No further pagination or load more available. Stopping.")
                            break
                        else:
                            listings.extend(more_new)
                            page_index += 1
                print(f"Final count: {len(listings)} listings collected.")
        except Exception as e:
            print("A fatal error occurred during the crawl process:", e)
            return None
        finally:
            if browser:
                await browser.close()
        return listings

    async def crawl_listing(self, listing_url: str) -> str:
        # optional: implement detail-page scraping if needed
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context()
            page = await context.new_page()
            await page.route("**/*", block_unnecessary_resources)
            await page.goto(listing_url, wait_until="domcontentloaded", timeout=60000)
            # small wait
            await page.wait_for_timeout(800)
            tree = html.fromstring(await page.content())
            desc = tree.xpath('//div[contains(@class,"description") or contains(@class,"o-description")]//text()')
            text = " ".join([t.strip() for t in desc if t.strip()])
            await browser.close()
            return text or "No description found."

    def set_filters_from_llm_response(self, llm_response: str):
        self.filters = {}
        for line in llm_response.strip().splitlines():
            if ':' in line:
                key, value = line.split(':', 1)
                self.filters[key.strip()] = value.strip()
        print(f"Filters set for CarWale: {self.filters}")
