"""
Gemini-powered natural language parser for WhatsApp restaurant ordering.

Understands Roman Urdu, English, Urdu in Latin script, mixed language, typos,
short confirmations ("haan", "ok", "yes", "ek aur"), contextual dish references
("ye wala", "woh 450 wala", "same"), multi-item orders, cart edits, and
delivery/takeaway/dine-in detail extraction.

IMPORTANT:
- Only identifies intents and references from the supplied tenant menu.
- Never invents items, IDs, prices, or policies.
- Django validates every item ID, calculates every price/total from the database,
  and creates orders only after explicit confirmation and complete details.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

ALLOWED_INTENTS = frozenset({
    "greet",
    "show_menu",
    "recommend",
    "show_cart",
    "add_items",
    "update_items",
    "remove_items",
    "confirm_order",
    "set_delivery_type",
    "set_address",
    "cancel",
    "out_of_menu",
    "off_topic",
    "unclear",
    "fallback",
})

_DELIVERY_ALIASES = {
    "delivery": "delivery",
    "deliver": "delivery",
    "home delivery": "delivery",
    "takeaway": "takeaway",
    "take away": "takeaway",
    "take_away": "takeaway",
    "take-away": "takeaway",
    "pickup": "takeaway",
    "pick up": "takeaway",
    "pick_up": "takeaway",
    "pick-up": "takeaway",
    "dine_in": "dine_in",
    "dine-in": "dine_in",
    "dine in": "dine_in",
    "dinein": "dine_in",
}


def _redact_secret(text: str, secret: str) -> str:
    """Remove an API key from log strings if present."""
    if not text or not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _coerce_int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalise_delivery_type(raw_type: Any) -> str | None:
    if raw_type is None:
        return None
    cleaned = re.sub(r"\s+", " ", str(raw_type).strip().lower())
    return _DELIVERY_ALIASES.get(cleaned)


def _normalise_result(
    parsed: Any,
    menu_items: list,
    cart_items: list | None = None,
) -> dict:
    """
    Validate and sanitize Gemini JSON output against the active restaurant menu.
    Ensures invalid or hallucinated dish IDs are stripped before Django sees them.
    """
    if not isinstance(parsed, dict):
        return {"intent": "fallback"}

    raw_intent = str(parsed.get("intent") or "").strip().lower()
    intent = raw_intent if raw_intent in ALLOWED_INTENTS else "unclear"

    valid_menu_ids: set[int] = set()
    for item in menu_items or []:
        if isinstance(item, dict) and item.get("id") is not None:
            item_id = _coerce_int(item.get("id"))
            if item_id is not None:
                valid_menu_ids.add(item_id)

    valid_cart_ids: set[int] = set()
    for c_item in cart_items or []:
        if isinstance(c_item, dict) and c_item.get("id") is not None:
            c_id = _coerce_int(c_item.get("id"))
            if c_id is not None:
                valid_cart_ids.add(c_id)

    allowed_ids = (
        valid_menu_ids | valid_cart_ids
        if intent in {"remove_items", "update_items"}
        else valid_menu_ids
    )

    merged_items: dict[int, int] = {}
    ordered_ids: list[int] = []
    raw_items = parsed.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            item_id = _coerce_int(entry.get("id"))
            if item_id is None or item_id not in allowed_ids:
                continue
            qty = _coerce_int(entry.get("qty"), default=1)
            if qty is None or qty <= 0:
                continue
            qty = max(1, min(99, qty))
            if item_id not in merged_items:
                ordered_ids.append(item_id)
                merged_items[item_id] = qty
            elif intent == "update_items":
                merged_items[item_id] = qty
            else:
                merged_items[item_id] = min(99, merged_items[item_id] + qty)

    items = [{"id": item_id, "qty": merged_items[item_id]} for item_id in ordered_ids]

    delivery_type = _normalise_delivery_type(parsed.get("delivery_type"))

    raw_address = parsed.get("address")
    address = str(raw_address).strip()[:400] if raw_address not in (None, "", "null") else None
    if address == "":
        address = None

    raw_phone = parsed.get("phone")
    phone = str(raw_phone).strip()[:32] if raw_phone not in (None, "", "null") else None
    if phone == "":
        phone = None

    raw_reply = parsed.get("reply")
    reply = str(raw_reply).strip()[:1500] if raw_reply not in (None, "null") else ""

    if intent == "add_items" and not items:
        intent = "out_of_menu" if reply else "unclear"

    return {
        "intent": intent,
        "items": items,
        "delivery_type": delivery_type,
        "address": address,
        "phone": phone,
        "reply": reply,
    }


def parse_whatsapp_message(
    user_text: str,
    restaurant_name: str,
    menu_items: list,
    cart_items: list | None = None,
    conversation_history: list | None = None,
    current_state: str = "idle",
    has_cart_items: bool = False,
    last_bot_prompt: str = "",
    delivery_type: str | None = None,
    known_address: str = "",
    known_phone: str = "",
) -> dict:
    """
    Call Gemini 2.5 Flash to classify intent and extract structured entities
    from a WhatsApp customer message. Returns {'intent': 'fallback'} if the API
    key is absent or an API/parse error occurs.
    """
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        logger.warning("[Gemini Parser] GEMINI_API_KEY is not configured.")
        return {"intent": "fallback"}

    model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    raw_timeout = _coerce_int(os.getenv("GEMINI_TIMEOUT", "18"), default=18) or 18
    timeout = max(5, min(45, raw_timeout))

    safe_history = []
    for entry in (conversation_history or [])[-10:]:
        if not isinstance(entry, dict):
            continue
        role = "model" if entry.get("role") in {"assistant", "model"} else "user"
        content = str(entry.get("text", "")).strip()
        if content:
            safe_history.append({"role": role, "parts": [{"text": content[:1500]}]})

    context = {
        "restaurant": restaurant_name,
        "current_state": current_state,
        "last_bot_prompt": (last_bot_prompt or "")[:500],
        "has_cart_items": bool(has_cart_items),
        "cart_items": cart_items or [],
        "selected_delivery_type": delivery_type,
        "known_address": known_address or None,
        "known_phone": known_phone or None,
        "available_menu_items": menu_items,
    }

    system_instruction = f"""
You are the natural-language ordering assistant for "{restaurant_name}".
Understand Roman Urdu, English, Urdu written in Latin letters, mixed language,
typos, short replies, references such as "ye wala", "woh 450 wala", "same",
"aur ek", "ek aur kar do", "remove that", and conversational context.

You ONLY assist with this restaurant's ordering. Never answer unrelated questions.
Never invent menu items, IDs, prices, availability, delivery fees, discounts or policies.
The supplied menu is the only source of available dishes. Django will validate every ID
and calculate every amount; you only identify the customer's intended action.

CONTEXT JSON:
{json.dumps(context, ensure_ascii=False)}

CONVERSATION HISTORY:
{json.dumps(safe_history, ensure_ascii=False)}

INTENTS:
- greet: greeting with no order action.
- show_menu: explicitly asks to see menu, categories, dishes or prices.
- recommend: asks for suggestions/recommendations ("best item", "kya acha hai", "recommend something").
  Recommend only items from available_menu_items with their prices.
- show_cart: asks what's in cart, current order, subtotal or total.
- add_items: asks to add/order one or more supplied menu items ("ek aur", "+1", "add 2 zinger and 1 fries").
  Return exact IDs and incremental quantities to ADD.
- update_items: asks to set an item to an exact total quantity ("make zinger 3", "sirf 1 burger kar do", "change fries to 2").
  Return exact IDs and the NEW target quantity (1..99).
- remove_items: asks to remove or decrease supplied cart item(s). Return exact IDs; qty is quantity to remove,
  or 99 if the customer wants the entire item removed.
- confirm_order: wants to proceed to checkout OR confirms the final order summary.
  Examples: "ok order it", "order it", "place my order", "checkout", "bas confirm",
  "haan order kar do", "theek hai order bhej do", "that's all", "done", "confirm".
- set_delivery_type: chooses delivery/takeaway/dine-in (delivery, takeaway, dine_in).
  Also extract delivery_type when mentioned alongside other info if clear.
- set_address: gives delivery address, contact phone number, or dine-in table number.
  Do not mistake food orders or single dish names for addresses.
- cancel: cancels the current cart/order.
- out_of_menu: requests an item not in the supplied menu.
- off_topic: unrelated request.
- unclear: ambiguous message or reference. Ask one concise clarification question.

IMPORTANT CONTEXT RULES:
1. "ok", "haan", "theek hai", "yes", "do it", "ji" depend on current_state and last_bot_prompt.
   - If last_bot_prompt asked to confirm placing the order (awaiting_confirmation), use confirm_order.
   - If last_bot_prompt asked whether to checkout and has_cart_items is true, use confirm_order.
   - If last_bot_prompt asked delivery/takeaway/dine-in, classify set_delivery_type if clear.
   - If last_bot_prompt asked for address or table number, classify set_address only when actual address/table info is provided.
2. Never classify "ok order it" as greet or show_menu.
3. If a reference could match multiple dishes, use unclear and ask which one by name.
4. If quantity is omitted for add_items, use 1. Quantities must be integers from 1 to 99.
5. If the customer says "same one" or "ek aur", use conversation_history/cart only if the referenced item is unambiguous.
6. If the customer says "remove it" and multiple cart items exist, use unclear and ask which item.
7. Ask only for the missing detail (delivery type, address+phone, or table number). Do not ask again for already provided details.
8. If delivery_type and address/phone are included along with an item/checkout phrase, populate all extracted fields cleanly.
9. Reply in the customer's language (Roman Urdu or English), briefly and naturally.
10. Never claim the order is already placed or confirmed in the kitchen. Django creates the order only after database validation and final confirmation.

Return ONLY valid JSON matching this schema:
{{
  "intent": "greet|show_menu|recommend|show_cart|add_items|update_items|remove_items|confirm_order|set_delivery_type|set_address|cancel|out_of_menu|off_topic|unclear",
  "items": [{{"id": 123, "qty": 1}}],
  "delivery_type": "delivery|takeaway|dine_in|null",
  "address": "address or table number or null",
  "phone": "phone number or null",
  "reply": "short customer-facing response"
}}
""".strip()

    contents = safe_history + [{"role": "user", "parts": [{"text": str(user_text)[:3000]}]}]
    payload = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "maxOutputTokens": 900,
        },
    }

    api_url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    request = urllib.request.Request(
        api_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_data = json.loads(response.read().decode("utf-8"))

        raw = response_data["candidates"][0]["content"]["parts"][0]["text"].strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
        parsed = json.loads(raw)
        return _normalise_result(parsed, menu_items, cart_items=cart_items)

    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        logger.error(
            "[Gemini Parser] HTTP %s: %s",
            exc.code,
            _redact_secret(body[:1500], api_key),
        )
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.exception(
            "[Gemini Parser] Invalid Gemini response: %s",
            _redact_secret(str(exc), api_key),
        )
    except Exception as exc:
        logger.error(
            "[Gemini Parser] Unexpected request failure: %s",
            _redact_secret(str(exc), api_key),
        )

    return {"intent": "fallback"}
