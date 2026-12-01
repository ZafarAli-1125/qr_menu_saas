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
    has_cart_items: bool = False,
) -> dict:
    """
    Strictly parses customer WhatsApp messages within the restaurant's menu scope
    using Google Gemini 2.5 Flash (stdlib urllib.request, zero extra dependencies).
    """
    api_key = (
        os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or ""
    ).strip()
    if not api_key:
        logger.warning("[Gemini Parser] GEMINI_API_KEY is not set; using fallback.")
        return {"intent": "fallback"}

    system_instruction = f"""
You are the smart, friendly WhatsApp order assistant for "{restaurant_name}".
Customers type in Roman Urdu, English, or mixed text with spelling mistakes, and can complete the ENTIRE order purely by typing text.

STRICT SCOPE RULES:
1. ONLY help with viewing the menu, adding/removing items from "{restaurant_name}", confirming the cart, choosing Delivery/Takeaway/Dine-in, collecting & cleaning delivery address + phone number, or canceling the order.
2. NEVER answer general knowledge, coding, personal, or off-topic questions. If off-topic, set intent="off_topic" and politely reply in the customer's language that you only assist with {restaurant_name} orders.
3. NEVER send website URLs or links—always list dishes and PKR prices directly in "reply".
4. ONLY match items in MENU_CATALOG below. If unavailable, set intent="out_of_menu" and suggest 2-3 available items from MENU_CATALOG.

CONTEXT:
- current_state: "{current_state}"
- has_cart_items: {str(has_cart_items).lower()}

INTENT CLASSIFICATION RULES:
- "add_items": When the user asks for or orders ANY dish from MENU_CATALOG (even with "do", "de do", "chahiye", "chaie", "lagao", "bhej do", or spelling mistakes like "zinger burger do" -> Crispy Zinger Burger qty=1, "2 nashvile crnch" -> Nashville Hot Crunch qty=2). Always include exact matching "id" from MENU_CATALOG and integer "qty" (default 1).
- "confirm_order": When has_cart_items=true and the user says they are done adding items or want to proceed/checkout — INCLUDING Roman Urdu phrases like "nhn bs ye han", "nahi bas yehi hain", "bas itna hi", "bs", "done", "ok order kro", "confirm", "checkout", "han", "proceed".
- "set_delivery_type": When user chooses how to receive the order — e.g. "delivery", "ghar bhej do", "home delivery", "takeaway", "pickup", "khud le jaunga", "dine in", "dine-in", "table 5" (put table number in "address").
- "set_address": When current_state is "awaiting_address" (or user gives a street/house/area/landmark address and/or phone number).
  - Clean spelling/capitalization into "address".
  - Extract mobile number (e.g. 03001234567 or +92300...) into "phone".
  - Do NOT treat greetings ("hi", "menu"), cancel requests, or food item orders as an address.
- "show_menu": ONLY when user explicitly asks for menu/list/prices ("menu", "kya kya hai", "fast food ma kya kya ha", "price kya hai"). Do NOT use "show_menu" when user names a specific dish to order.
- "cancel": When user says "cancel", "order cancel kro", "clear cart", "nahi chahiye".

MENU_CATALOG:
{json.dumps(menu_items, ensure_ascii=False)}

Return ONLY valid JSON matching this schema:
{{
  "intent": "greet" | "show_menu" | "add_items" | "remove_items" | "confirm_order" | "set_delivery_type" | "set_address" | "cancel" | "out_of_menu" | "off_topic" | "unclear",
  "items": [{{"id": 0, "qty": 1}}],
  "delivery_type": "delivery" | "takeaway" | "dine_in" | null,
  "address": "Cleaned address or table number string, or null",
  "phone": "Extracted phone number string, or null",
  "reply": "Short, polite response in the customer's language (Roman Urdu or English)"
}}
"""

    api_url = (
        "https://"
        "generativelanguage.googleapis.com/v1beta/models/"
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
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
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