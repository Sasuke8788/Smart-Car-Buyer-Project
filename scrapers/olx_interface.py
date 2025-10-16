# scrapers/olx_interface.py

import asyncio
import re
from abc import ABC, abstractmethod
from typing import Dict, List, Optional
from lxml import html
from playwright.async_api import Page, async_playwright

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
    async def crawl_listing(self, listing_url: str) -> str:
        pass

    @abstractmethod
    def set_filters_from_llm_response(self, llm_response: str):
        pass

class OLXInterface(WebsiteInterface):
    def __init__(self):
        super().__init__()
        self.base_url = "https://www.olx.in"

    def get_filters_info(self) -> str:
        # OLX search is primarily text-based, other filters are less reliable to automate.
        return """You are an assistant that extracts car requirements into a key-value format.
        Format: key: value (one per line)
        Keys:
        - city (pune)
        - Brand + Model (e.g., Honda City)
        """

    async def crawl(self) -> Optional[List[Dict[str, str]]]:
        listings = []
        browser = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=False)
                context = await browser.new_context()
                page = await context.new_page()
                await page.route("**/*", block_unnecessary_resources)

                # --- DEFINITIVE FIX: ---
                # 1. Navigate to the generic base URL.
                print(f"Navigating to base page: {self.base_url}")
                await page.goto(self.base_url, wait_until="domcontentloaded", timeout=60000)

                # 2. Wait for the main search bar to be visible. This is the new, critical step
                #    that ensures the page is fully interactive before we do anything.
                print("Waiting for page to become interactive...")
                await page.get_by_placeholder("Search cars, mobile phones and more...").wait_for(state="visible", timeout=20000)
                print("Page is interactive.")

                # 3. Manually set the location to defeat geolocation.
                city = self.filters.get('city', 'pune').capitalize()
                print(f"Manually setting location to {city}...")
                
                await page.locator('[data-aut-id="location-chooser"]').click()
                await page.locator('[data-aut-id="search-location-input"]').click()
                await page.locator('[data-aut-id="search-location-input"]').fill(city)
                await page.wait_for_timeout(1500) # Wait for suggestions to appear.
                
                await page.locator('[data-aut-id="location-suggestion-item"]').first.click()
                print(f"Location successfully set to {city}.")
                
                # 4. Now, perform the search for the car.
                query = self.filters.get("Brand + Model", "cars")
                print(f"Searching for '{query}'...")
                await page.get_by_placeholder("Search cars, mobile phones and more...").fill(query)
                await page.get_by_test_id("search-submit").click()
                
                # 5. Wait for the search results page to load and listings to appear.
                print("Waiting for search results to render...")
                first_listing_selector = '//li[@data-aut-id="item"]'
                await page.wait_for_selector(first_listing_selector, state='visible', timeout=30000)
                print("First car listing is visible. Proceeding to scrape.")

                tree = html.fromstring(await page.content())
                items = tree.xpath('//li[@data-aut-id="item"]')
                print(f"Found {len(items)} listing elements on the page.")

                if not items: return []

                for i, item in enumerate(items):
                    price_el = item.xpath('.//span[@data-aut-id="itemPrice"]/text()')
                    title_el = item.xpath('.//div[@data-aut-id="itemTitle"]/text()')
                    details_el = item.xpath('.//div[@data-aut-id="itemDetails"]/text()')
                    url_el = item.xpath('.//a/@href')

                    if not all([price_el, title_el, details_el, url_el]):
                        continue

                    title = title_el[0].strip()
                    price = price_el[0].strip()
                    details = details_el[0].strip()
                    url = self.base_url + url_el[0]
                    
                    year_match = re.search(r'(\d{4})', details)
                    km_match = re.search(r'([\d,]+)\s*km', details)
                    year = year_match.group(1) if year_match else "N/A"
                    mileage = km_match.group(0) if km_match else "N/A"

                    listings.append({
                        "id": f"OLX_{i}", "title": title, "price": price,
                        "year": year, "mileage": mileage, "url": url
                    })
                
                print(f"Final count: {len(listings)} valid listings extracted.")

        except Exception as e:
            print(f"A fatal error occurred during the OLX crawl process: {e}")
            return None
        finally:
            if browser: await browser.close()
        return listings

    async def crawl_listing(self, listing_url: str) -> str:
        return "Detailed listing information from OLX is not yet available."

    def set_filters_from_llm_response(self, llm_response: str):
        self.filters = {}
        for line in llm_response.strip().splitlines():
            if ':' in line:
                key, value = line.split(':', 1)
                self.filters[key.strip()] = value.strip()
        print(f"Filters set for OLX: {self.filters}")