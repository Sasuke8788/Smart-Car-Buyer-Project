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
    """Abstract base class for all website scrapers."""

    def __init__(self):
        self.base_url = ""
        self.url = ""
        self.filters: Dict[str, str] = {}

    @abstractmethod
    def get_filters_info(self) -> str:
        """Returns instructions for the LLM on how to format filters."""
        pass

    @abstractmethod
    async def crawl(self) -> Optional[List[Dict[str, str]]]:
        """Crawls the website for a list of items based on set filters."""
        pass

    @abstractmethod
    async def crawl_listing(self, listing_url: str) -> str:
        """Crawls a single listing page for detailed information."""
        pass

    @abstractmethod
    def set_filters_from_llm_response(self, llm_response: str):
        """Parses the LLM's response to set the scraper's filters."""
        pass


class CardekhoInterface(WebsiteInterface):
    """Scraper implementation for Cardekho.com."""

    def __init__(self):
        super().__init__()
        self.base_url = "https://www.cardekho.com"
        self.url = f"{self.base_url}/used-cars"

    def get_filters_info(self) -> str:
        """Provides a structured prompt for the LLM to extract user needs."""
        return """You are an assistant that extracts car requirements into a key-value format.
        Format: key: value (one per line)
        Keys:
        - city (pune)
        - Budget (1000000)
        - Brand + Model (Tata Harrier)
        - Body Type (SUV)
        - Fuel Type (Petrol)
        - Transmission (Manual)
        - Ownership (First owner)
        - Model Year (2021)
        - Seats (5 Seater)
        """

    def set_filters_from_llm_response(self, llm_response: str):
        """Parses the LLM's structured output into a filters dictionary."""
        self.filters = {}
        for line in llm_response.strip().splitlines():
            if ':' in line:
                key, value = line.split(':', 1)
                self.filters[key.strip()] = value.strip()
        print(f"Filters set: {self.filters}")

    async def _handle_city_selection(self, page: Page):
        """Robustly handles the mandatory city selection popup."""
        city = self.filters.get('city', 'pune').capitalize()
        print(f"Waiting for city selection popup...")
        popup_heading_locator = page.get_by_role("heading", name="What is your location?")
        await popup_heading_locator.wait_for(state='visible', timeout=20000)
        print(f"Popup found. Selecting '{city}'...")
        city_locator = page.get_by_role("listitem").filter(has_text=city)
        await city_locator.click()
        await popup_heading_locator.wait_for(state='hidden', timeout=15000)
        print("City selected and page has reloaded.")

    async def _click_filter_and_wait(self, page: Page, label_text: str):
        """Clicks a filter and waits for the page's loading spinner to disappear."""
        print(f"   - Applying filter: {label_text}")
        locator = page.locator("label").filter(has_text=re.compile(f"^{label_text}$"))
        await locator.click()
        overlay_locator = page.locator('span.gsc_overlay1')
        await overlay_locator.wait_for(state='hidden', timeout=20000)
        print(f"   - Successfully applied: {label_text}")

    async def _apply_filters(self, page: Page):
        """Iterates through the filters dictionary and applies them on the page."""
        print("Applying filters...")
        filter_order = ['Budget', 'Body Type', 'Brand + Model', 'Model Year', 'Fuel Type', 'Transmission', 'Ownership', 'Seats']
        
        for key in filter_order:
            if not self.filters.get(key): continue
            value = self.filters[key]
            
            try:
                if key == 'Budget':
                    budget_lakhs = int(value) / 100000
                    if budget_lakhs <= 2: label = "Under ₹2 Lakh"
                    elif budget_lakhs <= 3: label = "₹2 - ₹3 Lakh"
                    elif budget_lakhs <= 5: label = "₹3 - ₹5 Lakh"
                    elif budget_lakhs <= 8: label = "₹5 - ₹8 Lakh"
                    elif budget_lakhs <= 10: label = "₹8 - ₹10 Lakh"
                    else: label = "Above ₹10 Lakh"
                    await self._click_filter_and_wait(page, label)

                elif key == 'Brand + Model':
                    parts = value.split(' ', 1)
                    brand = parts[0]
                    model = parts[1] if len(parts) > 1 else None
                    if brand: await self._click_filter_and_wait(page, brand)
                    if model: await self._click_filter_and_wait(page, model)
                
                else:
                    await self._click_filter_and_wait(page, value)
            
            except Exception as e:
                print(f"Could not apply filter '{key}: {value}'. Error: {e}")

    async def crawl(self) -> Optional[List[Dict[str, str]]]:
        """Main method to automate the browser, apply filters, and scrape search results."""
        listings = []
        browser = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()
                page = await context.new_page()
                await page.route("**/*", block_unnecessary_resources)

                print(f"Navigating to base page: {self.url}")
                await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)
                await self._handle_city_selection(page)
                await self._apply_filters(page)

                print("All filters applied. Scraping results...")
                tree = html.fromstring(await page.content())
                items = tree.xpath('//div[@class="holder" and .//a[contains(@class, "carName")]]')
                print(f"Found {len(items)} listing elements on the page.")
                
                if not items: return []

                for i, item in enumerate(items):
                    title_el = item.xpath('.//div[contains(@class,"title")]/a')
                    price_el = item.xpath('.//span[@class="price"]')
                    details_el = item.xpath('.//div[contains(@class,"truncate")]/span/text()')

                    if not title_el or not price_el: continue

                    title = title_el[0].text_content().strip()
                    price = price_el[0].text_content().strip()
                    url = self.base_url + title_el[0].get('href', '')
                    
                    mileage = "N/A"
                    if details_el:
                        km_detail = next((d for d in details_el if "km" in d), None)
                        if km_detail: mileage = km_detail.strip()

                    listings.append({
                        "id": f"Cardekho_{i}", 
                        "title": title, 
                        "price": price, 
                        "mileage": mileage, 
                        "url": url
                    })
                
                print(f"Final count: {len(listings)} valid listings extracted.")
        except Exception as e:
            print(f"A fatal error occurred during the crawl process: {e}")
            return None
        finally:
            if browser: await browser.close()
        return listings

    async def crawl_listing(self, listing_url: str) -> str:
        """Navigates to a specific car listing page and scrapes its detailed information."""
        browser = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()
                page = await context.new_page()
                await page.route("**/*", block_unnecessary_resources)

                print(f"Navigating to listing: {listing_url}")
                await page.goto(listing_url, wait_until="domcontentloaded", timeout=60000)
                await page.locator('//div[@id="overview"]').wait_for(state='visible', timeout=20000)
                tree = html.fromstring(await page.content())
                
                # Extract Key Specifications
                spec_section = tree.xpath('//div[@id="keySpecsContainer"]')
                specs_text = "**Key Specifications:**\n"
                if spec_section:
                    spec_items = spec_section[0].xpath('.//li')
                    for item in spec_items:
                        full_text = ''.join(item.xpath('.//text()')).strip()
                        if full_text:
                            cleaned_text = re.sub(r'\s+', ' ', full_text)
                            specs_text += f"- {cleaned_text}\n"

                # Extract Vehicle Overview Summary
                overview_section = tree.xpath('//div[@id="overview" and contains(@class, "gsc_row")]')
                overview_text = "\n**Vehicle Overview:**\n"
                if overview_section:
                    overview_items = overview_section[0].xpath('.//li/div[1]')
                    for item in overview_items:
                        full_text = ''.join(item.xpath('.//text()')).strip()
                        if full_text:
                            cleaned_text = re.sub(r'\s+', ' ', full_text)
                            overview_text += f"- {cleaned_text}\n"

                if len(specs_text) < 30 and len(overview_text) < 30:
                    return "Sorry, I couldn't extract detailed information for this listing."
                
                return specs_text + overview_text
        except Exception as e:
            print(f"Error crawling listing URL {listing_url}: {e}")
            return f"An error occurred while trying to fetch details for this listing."
        finally:
            if browser: await browser.close()