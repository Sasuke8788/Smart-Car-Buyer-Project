import asyncio
import re
from abc import ABC, abstractmethod
from typing import Dict, List

from lxml import html
from patchright.async_api import async_playwright


async def scroll_to_bottom(page, scroll_delay=0.1):
    """
    Scroll to the bottom of the page iteratively to trigger dynamic content loading.
    """
    print("Scrolling through the page...")
    for _ in range(3): # Scroll a few times to be sure
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(scroll_delay + 0.2)
    print("Finished scrolling through the page.")


async def block_unnecessary_resources(route):
    """Blocks images, fonts, and stylesheets to speed up scraping."""
    if route.request.resource_type in ["image", "stylesheet", "font"]:
        await route.abort()
    else:
        await route.continue_()


class WebsiteInterface(ABC):
    def __init__(self):
        self.base_url = ""

    @abstractmethod
    async def crawl(self) -> List[Dict[str, str]]:
        pass

    @abstractmethod
    def get_filters_info(self) -> str:
        pass

    @abstractmethod
    def set_filters_from_llm_response(self, llm_response: str):
        pass


class AutotraderInterface(WebsiteInterface):
    def __init__(self):
        super().__init__()
        self.base_url = "https://www.autotrader.com/cars-for-sale/all-cars"
        self.url = self.base_url

    async def crawl(self) -> List[Dict[str, str]]:
        browser = None
        try:
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
            )
            page = await context.new_page()
            await page.route("**/*", block_unnecessary_resources)

            print(f"Loading page: {self.url}")
            await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)

            # --- FIX: Wait robustly for the listing container to be visible ---
            try:
                # This selector targets the main container for all the listings
                await page.wait_for_selector('div[data-cmp="inventoryListing"]', timeout=20000)
                print("Listings container found. Proceeding to scroll.")
            except Exception:
                print("Timed out waiting for listings to appear. The page might have no results or anti-bot measures are active.")
                await browser.close()
                return []

            await scroll_to_bottom(page)
            page_content = await page.content()
            tree = html.fromstring(page_content)
            
            # --- FIX: Use a more reliable class-based XPath ---
            listings_elements = tree.xpath('//div[contains(@class, "inventory-listing")]')
            
            listings = []
            for listing in listings_elements:
                # Target elements that are less likely to change
                title = listing.xpath('.//h2[@data-cmp="subheading"]/text()')
                price = listing.xpath('.//span[@data-cmp="firstPrice"]/text()')
                mileage = listing.xpath('.//div[@data-cmp="mileageSpecification"]/text()')
                url_path = listing.xpath('.//a[@data-cmp="link"]/@href')

                # Skip if essential info is missing
                if not title or not url_path:
                    continue

                car_data = {
                    'title': title[0].strip(),
                    'price': price[0].strip() if price else "Price not listed",
                    'mileage': mileage[0].strip() if mileage else "Mileage not listed",
                    'url': "https://www.autotrader.com" + url_path[0].split('?')[0]
                }
                
                car_id = f"{self.__class__.__name__}_{car_data['url'].split('/')[-1]}"
                car_data["id"] = car_id
                listings.append(car_data)
            
            print(f"Found {len(listings)} listings")
            return listings
        
        except Exception as e:
            print(f"A fatal error occurred during scraping: {e}")
            return []
        finally:
            if browser:
                await browser.close()

    async def crawl_listing(self, listing_url: str) -> str:
        # This function can be improved similarly, but for now we focus on the search results
        print(f"Crawling single listing: {listing_url}")
        return "Fetching detailed information for a single listing requires specific implementation."

    def get_filters_info(self) -> str:
        # --- FIX: A clear, unambiguous prompt using ONLY query parameters ---
        return f"""
        You are a helpful assistant that translates user requirements into a URL with query parameters for autotrader.com.
        The base URL is: https://www.autotrader.com/cars-for-sale/all-cars
        
        You MUST append filters as query parameters (e.g., ?key1=value1&key2=value2). Do NOT use path-based filters.
        
        VALID FILTERS:
        - makeCodeList: Car brand (e.g., 'FORD', 'BMW').
        - modelCodeList: Car model (e.g., 'F150PICKUP', '3_SERIES').
        - city: The city for the search (e.g., 'New York').
        - state: The 2-letter state code (e.g., 'NY').
        - zip: 5-digit zip code (e.g., '10001').
        - startYear: Minimum year (e.g., '2020').
        - endYear: Maximum year (e.g., '2024').
        - maxPrice: Maximum price as an integer (e.g., '40000').
        - newSearch: Always set this to 'true'.

        EXAMPLE SCENARIO:
        User needs: "I want a Ford F-150 from 2020 or newer in New York, NY with a budget of $40,000."

        EXAMPLE OUTPUT URL:
        "https://www.autotrader.com/cars-for-sale/all-cars?newSearch=true&makeCodeList=FORD&modelCodeList=F150PICKUP&city=New%20York&state=NY&startYear=2020&maxPrice=40000"

        Based on the user's needs, format the response as ONLY the complete URL.
        """

    def set_filters_from_llm_response(self, llm_response: str):
        # A slightly more robust check
        if llm_response.strip().startswith("https://www.autotrader.com/cars-for-sale"):
            self.url = llm_response.strip()
        else:
            raise ValueError("LLM provided an invalid URL format for AutoTrader.")