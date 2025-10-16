import asyncio
import os
import queue
import re
import threading
import time
import traceback
from enum import Enum
from typing import Dict, List, Literal, Optional

import gradio as gr
import nest_asyncio
from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, StateGraph
from langgraph.graph.message import MessagesState
from pydantic import BaseModel

from scrapers.cardekho_interface import CardekhoInterface, WebsiteInterface

nest_asyncio.apply()
load_dotenv()

os.environ["LANGCHAIN_TRACING_V2"] = "false"
gemini_api_key = os.getenv('GEMINI_API_KEY')
if not gemini_api_key:
    raise ValueError("ERROR: GEMINI_API_KEY not found. Please set it in your .env file.")
os.environ["GOOGLE_API_KEY"] = gemini_api_key

Gemini = ChatGoogleGenerativeAI(model="gemini-2.5-flash")

class State(MessagesState):
    user_needs: Optional[str] = None
    web_interfaces: List[WebsiteInterface] = []
    listings: List[Dict[str, str]] = []
    selected_listing: Optional[Dict[str, str]] = None
    additional_info: Optional[str] = None
    next_node: Optional[str] = None

class NextStep(Enum):
    ASK_USER_NEEDS = "ask_user_needs"
    BUILD_FILTERS = "build_filters"
    IRRELEVANT = "irrelevant"

class UserNeeds(BaseModel):
    user_needs: str
    next_step: NextStep

class UserResponse(BaseModel):
    action: Literal['select_listing', 'refine_search', 'end_conversation']
    listing_id: Optional[str] = None

USER_NEEDS_gemini = Gemini.with_structured_output(UserNeeds)
CLASSIFIER_gemini = Gemini.with_structured_output(UserResponse)

input_queue = queue.Queue()
output_queue = queue.Queue()
waiting_for_input = False

def get_user_input(*args, **kwargs):
    global waiting_for_input
    waiting_for_input = True
    user_input = input_queue.get()
    waiting_for_input = False
    return user_input

def show_assistant_output(*args, **kwargs):
    result = " ".join(map(str, args))
    result = re.sub(r'\033\[\d+m', '', result)
    output_queue.put(result)

def ask_user_needs(state: State) -> State:
    messages = state["messages"]
    if not messages:
        greeting = "Hello! I'm your car buying assistant. To help me find the perfect used car, please tell me your requirements (e.g., city, budget, car type, brand)."
        show_assistant_output(greeting)
        user_response = get_user_input()
        messages.append(HumanMessage(content=user_response))
    else:
        system_message = (
            "You are a helpful and friendly car buying assistant for a user in India. Your ONLY goal is to understand their needs for a used car. "
            "The user might use terms like 'Lakhs' for budget. Acknowledge this naturally. "
            "Your task is to gather details for these filters: City, Budget, Body Type, Brand + Model, Model Year, Ownership, Seats, Transmission, and Fuel Type. "
            "If the user provides new information, acknowledge it. Then, politely ask for the most important missing details, like Budget and Body Type. "
            "Keep your responses concise and focused on car requirements."
        )
        if state.get("user_needs"):
            system_message += f"\n\nSo far, I know this about the user's needs:\n{state['user_needs']}"

        response = Gemini.invoke([SystemMessage(content=system_message), *messages])
        show_assistant_output(response.content)
        user_response = get_user_input()
        messages.extend([AIMessage(content=response.content), HumanMessage(content=user_response)])

    summarization_prompt = [
        SystemMessage(
            "You are an expert at summarizing car requirements. Analyze the conversation and extract the user's needs into clear bullet points. "
            "Then, decide the next step. The user is looking for a used car in India."
        ),
        *messages,
        SystemMessage(
            "Based on the conversation summary, determine the next step: "
            "- If key details like budget and city are present, set next_step to 'build_filters'. "
            "- If the user has just said hello or not provided enough details, set next_step to 'ask_user_needs'. "
            "- If the topic is clearly not about buying a car, set next_step to 'irrelevant'."
        )
    ]

    parsed_response = USER_NEEDS_gemini.invoke(summarization_prompt)
    state["user_needs"] = parsed_response.user_needs
    state["next_node"] = parsed_response.next_step.value

    if state["next_node"] == 'build_filters':
        summary_message = f"OK, I've summarized your needs as follows:\n\n{state['user_needs']}\n\nI'll start searching now."
        messages.append(AIMessage(content=summary_message))
        show_assistant_output(summary_message)

    return state

def build_filters(state: State) -> State:
    show_assistant_output("Building search filters based on your needs...")
    interface = state["web_interfaces"][0]
    try:
        instructions = interface.get_filters_info()
        prompt = [
            SystemMessage(content=instructions),
            HumanMessage(content=f"Here are the user's car requirements:\n\n{state['user_needs']}")
        ]
        filter_str = Gemini.invoke(prompt).content.strip()
        interface.set_filters_from_llm_response(filter_str)
        show_assistant_output(f"Successfully set filters for {interface.__class__.__name__}.")
    except Exception as e:
        show_assistant_output(f"Sorry, I had trouble building the search filters. Error: {e}")
        state['next_node'] = 'ask_user_needs'
    return state

async def fetch_listings_from_sources(web_interfaces: List[WebsiteInterface]) -> List[Dict[str, str]]:
    tasks = [interface.crawl() for interface in web_interfaces]
    results = await asyncio.gather(*tasks)
    return [listing for sublist in results if sublist is not None for listing in sublist]

def search_listings(state: State) -> State:
    show_assistant_output("Searching for listings, this may take a moment...")
    listings = asyncio.run(fetch_listings_from_sources(state["web_interfaces"]))

    if listings is None:
        show_assistant_output("Sorry, I encountered an error while searching. Let's try refining the search.")
        state["next_node"] = "ask_user_needs"
        return state

    if not listings:
        show_assistant_output("I couldn't find any listings for those criteria. Let's try refining your search.")
        state["next_node"] = "ask_user_needs"
        return state

    state["listings"] = listings
    ai_message = f"Found {len(listings)} listings. Here are the top 5:\n\n"
    for i, listing in enumerate(listings[:5], 1):
        ai_message += f"**{i}. {listing.get('title', 'N/A')}**\n"
        ai_message += f"   - Price: {listing.get('price', 'N/A')}\n"
        ai_message += f"   - Mileage: {listing.get('mileage', 'N/A')}\n"
        ai_message += f"   - ID: `{listing.get('id', 'N/A')}`\n\n"

    ai_message += "You can select a listing by its ID, ask to refine the search, or type 'end' to finish."
    show_assistant_output(ai_message)

    user_response_text = get_user_input()
    classifier_prompt = [
        SystemMessage("Classify the user's response: 'select_listing', 'refine_search', or 'end_conversation'. If selecting, extract the listing_id."),
        HumanMessage(content=user_response_text)
    ]
    parsed_response = CLASSIFIER_gemini.invoke(classifier_prompt)
    state["messages"].append(HumanMessage(content=user_response_text))

    if parsed_response.action == "select_listing" and parsed_response.listing_id:
        raw_id = parsed_response.listing_id.strip().replace("`", "")
        selected_listing = next((l for l in listings if raw_id in l["id"]), None)
        if selected_listing:
            state["selected_listing"] = selected_listing
            state["next_node"] = "fetch_additional_info"
        else:
            show_assistant_output(f"Invalid ID '{raw_id}'. Please try again.")
            state["next_node"] = "search_listings"
    elif parsed_response.action == "refine_search":
        state["next_node"] = "ask_user_needs"
    else:
        state["next_node"] = "end"

    return state

def fetch_additional_info(state: State) -> State:
    listing = state.get("selected_listing")
    if not listing or not listing.get("url"):
        show_assistant_output("Something went wrong with that listing. Let's go back to the search results.")
        state["next_node"] = "search_listings"
        return state

    show_assistant_output(f"Fetching more details for: {listing.get('title', 'N/A')}...")
    interface = state["web_interfaces"][0]

    details = asyncio.run(interface.crawl_listing(listing["url"]))
    state["additional_info"] = details
    show_assistant_output(details)

    show_assistant_output("\nYou can select another listing by ID, refine the search, or type 'end' to finish.")

    user_response_text = get_user_input()
    classifier_prompt = [
        SystemMessage("Classify the user's response: 'select_listing', 'refine_search', or 'end_conversation'. If selecting, extract the listing_id."),
        HumanMessage(content=user_response_text)
    ]
    parsed_response = CLASSIFIER_gemini.invoke(classifier_prompt)
    state["messages"].append(HumanMessage(content=user_response_text))

    if parsed_response.action == "select_listing" and parsed_response.listing_id:
        raw_id = parsed_response.listing_id.strip().replace("`", "")
        selected_listing = next((l for l in state["listings"] if raw_id in l["id"]), None)
        if selected_listing:
            state["selected_listing"] = selected_listing
            state["next_node"] = "fetch_additional_info"
        else:
            show_assistant_output(f"Invalid ID '{raw_id}'. Please try again.")
            state["next_node"] = "search_listings"
    elif parsed_response.action == "refine_search":
        state["next_node"] = "ask_user_needs"
    else:
        state["next_node"] = "end"

    return state

workflow = StateGraph(State)

workflow.add_node("ask_user_needs", ask_user_needs)
workflow.add_node("build_filters", build_filters)
workflow.add_node("search_listings", search_listings)
workflow.add_node("fetch_additional_info", fetch_additional_info)

workflow.set_entry_point("ask_user_needs")
workflow.add_conditional_edges(
    "ask_user_needs",
    lambda state: state["next_node"],
    {"build_filters": "build_filters", "ask_user_needs": "ask_user_needs", "irrelevant": END}
)
workflow.add_edge("build_filters", "search_listings")
workflow.add_conditional_edges(
    "search_listings",
    lambda state: state["next_node"],
    {"fetch_additional_info": "fetch_additional_info", "ask_user_needs": "ask_user_needs", "search_listings": "search_listings", "end": END}
)
workflow.add_conditional_edges(
    "fetch_additional_info",
    lambda state: state["next_node"],
    {"fetch_additional_info": "fetch_additional_info", "ask_user_needs": "ask_user_needs", "search_listings": "search_listings", "end": END}
)

app = workflow.compile()

def run_car_buyer_agent():
    try:
        initial_state = State(web_interfaces=[CardekhoInterface()], messages=[])
        app.invoke(initial_state)
        show_assistant_output("Conversation ended. Thank you!")
    except Exception as e:
        error_message = f"**AGENT ERROR:** An unexpected error occurred.\n\n```\n{traceback.format_exc()}\n```"
        show_assistant_output(error_message)

def interact_with_agent(user_message, history):
    current_response = ""
    if user_message:
        input_queue.put(user_message)

    while True:
        try:
            message_part = output_queue.get(timeout=0.1)
            if message_part is not None:
                current_response += message_part + "\n"
                yield current_response
        except queue.Empty:
            if waiting_for_input or not agent_thread.is_alive():
                break
            time.sleep(0.1)

    if current_response:
        yield current_response

if __name__ == "__main__":
    agent_thread = threading.Thread(target=run_car_buyer_agent, daemon=True)
    agent_thread.start()

    initial_message = ""
    for message in interact_with_agent(None, []):
        initial_message = message

    chatbot = gr.Chatbot(
        value=[{"role": "assistant", "content": initial_message.strip()}] if initial_message else [],
        type="messages",
        label="Car Buyer Chatbot",
        height=600,
        show_label=False
    )

    gr.ChatInterface(
        interact_with_agent,
        chatbot=chatbot,
        title="Smart Car Buyer Agent 🚗",
        description="I'm here to help you find the perfect used car. Type your requirements to start!"
    ).launch()