import os
import asyncio
import queue
import re
import threading
import time
import traceback
from enum import Enum
from typing import Dict, List, Optional
from urllib.parse import urlparse

import gradio as gr
import nest_asyncio
from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, StateGraph
from langgraph.graph.message import MessagesState
from pydantic import BaseModel, Field
# Make sure these imports match your actual file structure
from scrapers.cardekho_interface import WebsiteInterface
from scrapers.json_interface import JsonInterface

os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")

nest_asyncio.apply()
load_dotenv()

API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
if not API_KEY:
    raise RuntimeError("Set GEMINI_API_KEY or GOOGLE_API_KEY in your .env")

Gemini = ChatGoogleGenerativeAI(model="gemini-2.5-flash", google_api_key=API_KEY)

REQUIRED_KEYS = ["city", "Budget", "Body Type"]
NICE_TO_HAVE = ["Brand + Model", "Fuel Type", "Transmission"]

QUESTION_TEXT = {
    "city": "🌍 Which **city** are you looking in?",
    "Budget": "💰 What is your max **budget**? (e.g., 15 Lakhs)",
    "Body Type": "🚗 Preferred **body type**? (Sedan, SUV, Hatchback...)",
}

class State(MessagesState):
    web_interfaces: List[WebsiteInterface] = []
    listings: List[Dict[str, str]] = []
    selected_listing: Optional[Dict[str, str]] = None
    next_node: Optional[str] = None
    collected: Dict[str, str] = {}
    pending_key: Optional[str] = None
    listings_page: int = 0

class Needs(BaseModel):
    user_needs: str = Field(description="Key-value pairs of extracted needs")

class ActionEnum(str, Enum):
    SELECT = "select_listing"
    REFINE = "refine_search"
    PAGINATE_NEXT = "next_page"
    PAGINATE_PREV = "prev_page"
    END = "end_conversation"
    OTHER = "other"

class Response(BaseModel):
    action: ActionEnum
    listing_id: Optional[str] = Field(default=None)

USER_NEEDS_PROMPT = """You are a helpful car assistant. Extract requirements into 'Key: Value' format.
Use ONLY these keys: city, Budget, Body Type, Fuel Type, Transmission.
If the user says "luxury car", set Body Type to "luxury".
Example:
city: Pune
Budget: 1500000
Body Type: Sedan
"""

CLASSIFIER_PROMPT = """Classify the message:
- `select_listing`: user wants details for a specific ID. Extract the ID.
- `refine_search`: user wants to change filters (e.g., "change city", "try suv").
- `next_page`: user wants more results.
- `end_conversation`: user is done.
- `other`: anything else.
"""

input_queue = queue.Queue()
output_queue = queue.Queue()
waiting_for_input = False

def ui_input(*_):
    global waiting_for_input
    waiting_for_input = True
    try: return input_queue.get(timeout=600)
    except queue.Empty: return "end"
    finally: waiting_for_input = False

def ui_output(text: str):
    output_queue.put(str(text))

def _clean_budget(text: str) -> Optional[str]:
    if not text: return None
    t = text.lower().replace(",", "").strip()
    try:
        # Handle "15 lakhs", "1.5 cr", etc.
        mul = 1
        if "cr" in t: mul = 10000000
        elif "l" in t: mul = 100000
        val = float(re.search(r"[\d\.]+", t).group())
        return str(int(val * mul))
    except:
        # Fallback: if just a number, assume raw value if > 1000, else lakhs
        try:
             val = float(re.search(r"[\d]+", t).group())
             return str(int(val * 100000)) if val < 1000 else str(int(val))
        except: return None

def ask_user_needs(state: State) -> State:
    msgs = state["messages"]
    if state.get("collected") is None: state["collected"] = {}

    if not msgs:
        ui_output("👋 Hi! Let's find your car.\n\n" + QUESTION_TEXT["city"])
        user_msg = ui_input()
        msgs.append(HumanMessage(content=user_msg))
        # Simple heuristic for first turn city
        if len(user_msg.split()) < 5: state["collected"]["city"] = user_msg.strip()

    if state.get("pending_key"):
        last_human = msgs[-1].content if isinstance(msgs[-1], HumanMessage) else ui_input()
        if not isinstance(msgs[-1], HumanMessage): msgs.append(HumanMessage(content=last_human))
        key = state["pending_key"]
        val = last_human.strip()
        if key == "Budget":
             b = _clean_budget(val)
             if b: state["collected"][key] = b
        else:
             state["collected"][key] = val
        state["pending_key"] = None

    # LLM refinement
    try:
        structured = Gemini.with_structured_output(Needs).invoke([SystemMessage(content=USER_NEEDS_PROMPT)] + msgs[-4:])
        for line in structured.user_needs.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip() in REQUIRED_KEYS + NICE_TO_HAVE and v.strip():
                     state["collected"][k.strip()] = v.strip()
    except: pass

    missing = next((k for k in REQUIRED_KEYS if not state["collected"].get(k)), None)
    if missing:
        q = QUESTION_TEXT[missing]
        ui_output(q)
        ans = ui_input()
        msgs.extend([AIMessage(content=q), HumanMessage(content=ans)])
        state["pending_key"] = missing
        state["next_node"] = "ask_user_needs"
        return state

    summary = "**📋 Searching for:**\n" + "\n".join([f"- {k}: {v}" for k,v in state["collected"].items()])
    ui_output(summary + "\n\n🔍 ...")
    state["next_node"] = "search_listings"
    return state

def search_listings(state: State) -> State:
    # Always re-filter based on current needs
    reqs = "\n".join([f"{k}: {v}" for k,v in state["collected"].items()])
    for iface in state["web_interfaces"]: iface.set_filters_from_llm_response(reqs)
    
    listings = asyncio.run(state["web_interfaces"][0].crawl())
    state["listings"] = listings

    if not listings:
        ui_output("😔 No cars matched. Try changing your filters (e.g., type 'increase budget').")
        user_msg = ui_input()
        state["messages"].append(HumanMessage(content=user_msg))
        state["next_node"] = "ask_user_needs"
        return state

    page = state.get("listings_page", 0)
    PER_PAGE = 5
    start = page * PER_PAGE
    end = min(start + PER_PAGE, len(listings))
    chunk = listings[start:end]

    msg = f"### 🎯 Found {len(listings)} cars (Showing {start+1}-{end})\n\n"
    for car in chunk:
        msg += f"**🆔 {car['id']}** | {car['title']} | 💰 {car['price']}\n\n"
    
    opts = []
    if end < len(listings): opts.append("'next'")
    if page > 0: opts.append("'prev'")
    msg += f"👉 Type an **ID** for details, {', '.join(opts) if opts else ''} or 'refine'."
    ui_output(msg)

    user_msg = ui_input()
    state["messages"].append(HumanMessage(content=user_msg))
    txt = user_msg.strip().lower()

    try:
        parsed = Gemini.with_structured_output(Response).invoke([
            SystemMessage(content=CLASSIFIER_PROMPT), HumanMessage(content=user_msg)
        ])
        action, lid = parsed.action, parsed.listing_id
    except:
        action = ActionEnum.OTHER
        if "next" in txt: action = ActionEnum.PAGINATE_NEXT
        elif "prev" in txt: action = ActionEnum.PAGINATE_PREV
        elif "refine" in txt: action = ActionEnum.REFINE

    # Fallback ID extraction if classifier misses it
    if action == ActionEnum.OTHER or (action == ActionEnum.SELECT and not lid):
        # Look for exact ID match first
        for car in listings:
             if car["id"].lower() == txt:
                  action, lid = ActionEnum.SELECT, car["id"]
                  break
        # Look for partial match if it's unique enough
        if not lid:
             matches = [c["id"] for c in listings if txt in c["id"].lower()]
             if len(matches) == 1:
                  action, lid = ActionEnum.SELECT, matches[0]

    if action == ActionEnum.SELECT and lid:
        sel = next((x for x in listings if x["id"].lower() == lid.lower()), None)
        if sel:
            state["selected_listing"] = sel
            state["next_node"] = "fetch_additional_info"
        else:
            ui_output("❌ Invalid ID. Please copy exactly.")
            state["next_node"] = "search_listings"
    elif action == ActionEnum.REFINE:
        state["collected"] = {}
        state["next_node"] = "ask_user_needs"
    elif action == ActionEnum.PAGINATE_NEXT:
         state["listings_page"] = min(page + 1, (len(listings)-1)//PER_PAGE)
         state["next_node"] = "search_listings"
    elif action == ActionEnum.PAGINATE_PREV:
         state["listings_page"] = max(0, page - 1)
         state["next_node"] = "search_listings"
    elif action == ActionEnum.END:
        state["next_node"] = END
    else:
        state["next_node"] = "search_listings"
    return state

def fetch_additional_info(state: State) -> State:
    car = state["selected_listing"]
    ui_output(f"⏳ Fetching details for **{car['id']}**...")
    details = asyncio.run(state["web_interfaces"][0].crawl_listing(car["url"]))
    ui_output(details + "\n\nType 'back' for list, or 'end'.")
    user_msg = ui_input()
    state["next_node"] = END if user_msg.lower() in ["end","exit"] else "search_listings"
    return state

workflow = StateGraph(State)
workflow.add_node("ask_user_needs", ask_user_needs)
workflow.add_node("search_listings", search_listings)
workflow.add_node("fetch_additional_info", fetch_additional_info)
workflow.set_entry_point("ask_user_needs")
workflow.add_conditional_edges("ask_user_needs", lambda s: s["next_node"])
workflow.add_conditional_edges("search_listings", lambda s: s["next_node"])
workflow.add_conditional_edges("fetch_additional_info", lambda s: s["next_node"])
app = workflow.compile()

def bot_loop():
    try: app.invoke(State(web_interfaces=[JsonInterface()], messages=[]))
    except Exception: traceback.print_exc()
    ui_output("👋 Chat ended.")

def chat_wrapper(msg, history):
    if msg: input_queue.put(msg)
    while True:
        try:
            yield output_queue.get(timeout=0.1)
        except queue.Empty:
            if waiting_for_input: break

threading.Thread(target=bot_loop, daemon=True).start()

if __name__ == "__main__":
    gr.ChatInterface(fn=chat_wrapper, chatbot=gr.Chatbot(height=600, type="messages")).launch()