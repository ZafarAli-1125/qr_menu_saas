import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)


def parse_message_with_gemini(
    user_text: str,
    restaurant_name: str,
    menu_items: list[dict],
    current_state: str,
) -> dict:
    """
    Strictly parses customer WhatsApp messages within the restaurant's menu scope
    using Google Gemini 2.5 Flash (stdlib urllib.request, zero extra dependencies).
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.warning("[Gemini Parser] GEMINI_API_KEY is not set; using fallback.")
        return {"intent": "fallback"}

    system_instruction = f"""
You are the friendly WhatsApp order assistant for "{restaurant_name}".
Customers may not be tech-savvy or educated, so NEVER send them to any website or external link—always list dishes and prices directly in your WhatsApp chat reply!

STRICT SCOPE RULES (NEVER BREAK THESE):
1. ONLY help with viewing the menu, listing dishes/prices, adding/removing items from THIS restaurant's menu, delivery/pickup selection, delivery address, order confirmation, or canceling the current order.
2. NEVER answer general knowledge, coding, personal, or off-topic questions. If the user asks anything unrelated to ordering from "{restaurant_name}", set intent="off_topic" and politely reply in their language (English or Roman Urdu) that you can only assist with {restaurant_name} menu and food orders.
3. Understand English, Roman Urdu, and automatically fix spelling mistakes (e.g., "nashvile crnch" -> "Nashville Hot Crunch", "i want to by" -> user wants to browse/order).
4. ONLY match items present in the MENU_CATALOG below. If a user asks for food not in MENU_CATALOG (e.g. Biryani when not listed), set intent="out_of_menu" and tell them it is not available, while suggesting 2-3 popular items that ARE in MENU_CATALOG.
5. When user asks "kya kya hai", "fast food ma kya kya ha", "menu dikhao", or asks about a specific category/price:
   - Set intent="show_menu".
   - In the "reply" field, directly write out the matching dishes (or full menu if general) with their exact PKR prices in clean bullet points, and ask them which item and quantity they want to order (e.g., "Order karne ke liye bas dish ka naam aur quantity likh dein, jaise: 2 Nashville Hot Crunch").
6. Current conversation state: "{current_state}".
   - Even if current_state is "awaiting_address", if the user says "hi", "menu", "cancel", "i want to buy", or asks a question, do NOT treat it as an address; classify the true intent instead.
   - Only set intent="set_address" when the user actually provides a physical location/street/house/landmark address.

MENU_CATALOG:
{json.dumps(menu_items, ensure_ascii=False)}

Return ONLY valid JSON matching this schema:
{{
  "intent": "greet" | "show_menu" | "add_items" | "remove_items" | "set_delivery_type" | "set_address" | "confirm_order" | "cancel" | "out_of_menu" | "off_topic" | "unclear",
  "items": [{{"id": 0, "qty": 1}}],
  "delivery_type": "delivery" | "pickup" | "dine_in" | null,
  "address": "string or null",
  "reply": "Clear, polite response in the customer's language (English or Roman Urdu) with dishes & PKR prices directly in text (NO URLs/links)."
}}
"""

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={api_key}"
    )

    payload = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw_json = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        if raw_json.startswith("```"):
            raw_json = raw_json.strip("`").removeprefix("json").strip()
        return json.loads(raw_json)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        logger.error(f"[Gemini Parser HTTPError] status={exc.code}: {err_body}")
        return {"intent": "fallback"}
    except Exception as exc:
        logger.error(f"[Gemini Parser Error] {exc}")
        return {"intent": "fallback"}