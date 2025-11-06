import json
import re
from pathlib import Path
from typing import Dict, List, Optional
from .cardekho_interface import WebsiteInterface

def _fmt_price(inr: Optional[int]) -> str:
    if inr is None: return "N/A"
    if inr >= 100000:
        s = f"{inr/100000:.2f}".rstrip("0").rstrip(".")
        return f"₹{s} Lakh"
    return f"₹{inr:,}"

def _normalize(text: Optional[str]) -> str:
    return text.strip().lower() if text else ""

class JsonInterface(WebsiteInterface):
    def __init__(self, data_path: str = "mock_data/cars.json"):
        super().__init__()
        self.base_url = "https://www.cardekho.com"
        try:
            root = Path(__file__).resolve().parents[1]
            p = (root / data_path).resolve()
            txt = p.read_text(encoding="utf-8")
            self._items = json.loads(txt)
        except Exception as e:
            print(f"Error loading JSON: {e}")
            self._items = []
        self.filters: Dict[str, str] = {}

    # --- RESTORED MISSING METHOD ---
    def get_filters_info(self) -> str:
        return "Required filters: city, Budget, Body Type, Fuel Type, Transmission"
    # -------------------------------

    def set_filters_from_llm_response(self, text: str):
        self.filters = {}
        for line in text.strip().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                val = v.strip()
                if val and val.lower() not in ["n/a", "any", "dont know"]:
                    self.filters[k.strip()] = val

    def _passes_filters(self, car: Dict) -> bool:
        f = self.filters

        # 1. City (Fuzzy match)
        if f.get("city"):
            want = _normalize(f["city"])
            have = _normalize(car.get("city", ""))
            if want not in have and have not in want: return False

        # 2. Budget (Max Price)
        if f.get("Budget"):
            try:
                b_text = f["Budget"].lower().replace(",", "")
                if "l" in b_text:
                     val = float(re.search(r"[\d\.]+", b_text).group()) * 100000
                else:
                     val = float(re.search(r"[\d]+", b_text).group())
                if car.get("price_inr", 0) > val: return False
            except: pass

        # 3. Body Type (Fuzzy match)
        if f.get("Body Type"):
            want = _normalize(f["Body Type"])
            have = _normalize(car.get("body_type", ""))
            if want not in have:
                 is_luxury_brand = car.get("brand") in ["Mercedes-Benz", "BMW", "Audi", "Lexus", "Volvo", "Jaguar", "Land Rover"]
                 if "luxury" in want and not is_luxury_brand: return False
                 if "luxury" not in want and want not in have: return False

        # 4. Fuel (Fuzzy)
        if f.get("Fuel Type"):
             if _normalize(f["Fuel Type"]) not in _normalize(car.get("fuel", "")): return False

        # 5. Transmission (Fuzzy)
        if f.get("Transmission"):
             want_t = _normalize(f["Transmission"])
             have_t = _normalize(car.get("transmission", ""))
             if want_t in ["auto", "automatic"] and "auto" not in have_t: return False
             if want_t == "manual" and "manual" not in have_t: return False

        return True

    async def crawl(self) -> List[Dict[str, str]]:
        results = []
        for car in self._items:
            if self._passes_filters(car):
                title = f"{car.get('year')} {car.get('brand')} {car.get('model')} {car.get('variant')}"
                results.append({
                    "id": car.get("id"),
                    "title": title,
                    "price": _fmt_price(car.get("price_inr")),
                    "url": car.get("url")
                })
        return results

    async def crawl_listing(self, url: str) -> str:
        car = next((x for x in self._items if x.get("url") == url), None)
        if not car: return "❌ Details not found."
        
        lines = [
            f"### 🚗 {car.get('year')} {car.get('brand')} {car.get('model')}",
            f"**Variant:** {car.get('variant')}",
            "",
            "| Feature | Details |",
            "| :--- | :--- |",
            f"| 💰 **Price** | **{_fmt_price(car.get('price_inr'))}** |",
            f"| 📍 City | {car.get('city')} |",
            f"| 🚘 Body | {car.get('body_type')} |",
            f"| ⛽ Fuel | {car.get('fuel')} |",
            f"| ⚙️ Transmission | {car.get('transmission')} |",
            f"| 💺 Seats | {car.get('seats')} |",
            f"| 👤 Ownership | {car.get('ownership')} |",
            "",
            f"[🔗 View on CarDekho]({car.get('url')})"
        ]
        return "\n".join(lines)