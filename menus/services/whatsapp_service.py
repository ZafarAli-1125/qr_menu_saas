"""
Meta WhatsApp Cloud API service and multi-tenant ordering engine.

Handles:
- Outbound Graph API messaging (text, interactive buttons/lists, templates)
- Safe token handling and optional long-lived Meta User token refresh
- 24-hour customer service window tracking & template fallback enforcement
- 60-day stale session/cart cleanup for inactive customers
- Hybrid interactive + Gemini AI conversational ordering per (restaurant, sender)
- Strict Django-validated cart management and transactional order creation
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from menus.ai_parser import parse_whatsapp_message
from menus.models import MenuCategory, MenuItem, Order, WhatsAppConfig, WhatsAppSession
from menus.services.order_service import create_order, normalize_phone

logger = logging.getLogger(__name__)

# Meta's Customer Service Window is strictly 24 hours from the customer's
# latest inbound message (distinct from 60-day session retention and OAuth tokens).
CUSTOMER_SERVICE_WINDOW = timedelta(hours=24)
SESSION_RETENTION_WINDOW = timedelta(days=60)
MAX_HISTORY_TURNS = 12
TOKEN_REFRESH_THRESHOLD = timedelta(days=15)

_ORDER_TYPE_LABELS = {
    Order.TYPE_DELIVERY: 'Delivery',
    Order.TYPE_TAKEAWAY: 'Takeaway',
    Order.TYPE_DINE_IN: 'Dine-In',
}


def _set_if_attr(obj, attr_name: str, value) -> None:
    if hasattr(obj, attr_name):
        setattr(obj, attr_name, value)


def _redact_secrets(text: str, *secrets: str) -> str:
    cleaned = str(text or '')
    for secret in secrets:
        s = str(secret or '').strip()
        if s:
            cleaned = cleaned.replace(s, '[REDACTED]')
    cleaned = re.sub(r'EA[A-Za-z0-9_-]{16,}', '[REDACTED_TOKEN]', cleaned)
    return cleaned


def _recipient_id(raw_phone_or_id: str) -> str:
    """
    Convert stored sender identifier into Meta Cloud API 'to' recipient.
    Unwraps 'user:<bsuid>' for Meta 2026 user IDs; normalizes phone numbers.
    """
    raw = str(raw_phone_or_id or '').strip()
    if not raw:
        return ''
    if raw.startswith('user:'):
        return raw[5:].strip()
    return normalize_phone(raw)


def _post_graph_api(config: WhatsAppConfig, payload: dict) -> dict:
    """
    Execute an outbound HTTP POST to Meta Graph API messages endpoint.
    Sanitizes api_version and phone_id and never logs access tokens.
    """
    if not config or not config.phone_number_id or not config.access_token:
        msg = 'Missing WhatsApp Phone Number ID or Access Token.'
        logger.warning('[WhatsApp API] Skipped send: %s', msg)
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': msg}

    raw_ver = re.sub(r'[\[\]]', '', str(getattr(config, 'api_version', '') or 'v25.0').strip())
    api_version = raw_ver if (raw_ver.startswith('v') and len(raw_ver) <= 10) else 'v25.0'

    phone_id = re.sub(r'[^0-9]', '', str(config.phone_number_id or ''))
    if not phone_id:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'Invalid WhatsApp Phone Number ID.'}

    token = config.access_token.strip()
    graph_url = f'https://graph.facebook.com/{api_version}/{phone_id}/messages'

    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    }
    req = urllib.request.Request(graph_url, data=body, headers=headers, method='POST')

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode('utf-8')
            data = json.loads(raw) if raw else {}
            return {'ok': True, 'status_code': resp.status, 'data': data, 'error': ''}
    except urllib.error.HTTPError as exc:
        raw_err = ''
        err_data = {}
        try:
            raw_err = exc.read().decode('utf-8', errors='ignore')
            err_data = json.loads(raw_err) if raw_err else {}
        except Exception:
            pass
        err_msg = (
            err_data.get('error', {}).get('message')
            or raw_err
            or f'HTTP {exc.code}: {exc.reason}'
        )
        safe_err = _redact_secrets(err_msg, token)
        logger.error('[WhatsApp API HTTPError] status=%s phone_id=%s: %s', exc.code, phone_id, safe_err)
        return {'ok': False, 'status_code': exc.code, 'data': err_data, 'error': safe_err}
    except Exception as exc:
        safe_err = _redact_secrets(str(exc), token)
        logger.error('[WhatsApp API Error] phone_id=%s: %s', phone_id, safe_err)
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': safe_err}


def refresh_whatsapp_access_token(config: WhatsAppConfig, force: bool = False) -> dict:
    """
    Refresh a 60-day Meta long-lived User access token before expiration (<= 15 days left)
    using META_APP_ID / META_APP_SECRET from environment variables.

    Note: Meta System User tokens typically do not expire unless revoked and have
    token_expires_at = None; this helper will not touch them unless force=True.
    Never overwrites an existing valid token if the Meta request fails or returns empty.
    """
    if not config or not (config.access_token or '').strip():
        return {'ok': False, 'refreshed': False, 'error': 'No access token stored.'}

    now = timezone.now()
    token_expires_at = getattr(config, 'token_expires_at', None)
    if not force:
        if not token_expires_at:
            return {'ok': True, 'refreshed': False, 'reason': 'no_expiry_tracked'}
        if (token_expires_at - now) > TOKEN_REFRESH_THRESHOLD:
            return {'ok': True, 'refreshed': False, 'reason': 'token_still_fresh'}

    app_id = (os.getenv('META_APP_ID') or os.getenv('WHATSAPP_APP_ID') or '').strip()
    app_secret = (os.getenv('META_APP_SECRET') or os.getenv('WHATSAPP_APP_SECRET') or '').strip()
    if not app_id or not app_secret:
        err = 'META_APP_ID and META_APP_SECRET environment variables are required to refresh tokens.'
        if hasattr(config, 'last_token_error'):
            config.last_token_error = err
            config.save(update_fields=['last_token_error'])
        logger.warning('[WhatsApp Token Refresh] Skipped for %s: missing app credentials.', config.restaurant_id)
        return {'ok': False, 'refreshed': False, 'error': err}

    raw_ver = re.sub(r'[\[\]]', '', str(getattr(config, 'api_version', '') or 'v25.0').strip())
    api_version = raw_ver if (raw_ver.startswith('v') and len(raw_ver) <= 10) else 'v25.0'
    current_token = config.access_token.strip()

    query = urllib.parse.urlencode({
        'grant_type': 'fb_exchange_token',
        'client_id': app_id,
        'client_secret': app_secret,
        'fb_exchange_token': current_token,
    })
    url = f'https://graph.facebook.com/{api_version}/oauth/access_token?{query}'
    req = urllib.request.Request(url, method='GET')

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode('utf-8') or '{}')
        new_token = str(payload.get('access_token') or '').strip()
        if not new_token:
            raise ValueError('Meta OAuth response did not include a non-empty access_token.')

        expires_in = payload.get('expires_in')
        config.access_token = new_token
        update_fields = ['access_token']
        if hasattr(config, 'token_refreshed_at'):
            config.token_refreshed_at = now
            update_fields.append('token_refreshed_at')
        if expires_in and str(expires_in).isdigit() and hasattr(config, 'token_expires_at'):
            config.token_expires_at = now + timedelta(seconds=int(expires_in))
            update_fields.append('token_expires_at')
        if hasattr(config, 'last_token_error'):
            config.last_token_error = ''
            update_fields.append('last_token_error')
        config.save(update_fields=update_fields)
        return {'ok': True, 'refreshed': True, 'expires_at': getattr(config, 'token_expires_at', None)}
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode('utf-8', errors='ignore')
        safe_err = _redact_secrets(raw_err or f'HTTP {exc.code}', current_token, app_secret)[:500]
        if hasattr(config, 'last_token_error'):
            config.last_token_error = safe_err
            config.save(update_fields=['last_token_error'])
        logger.error('[WhatsApp Token Refresh] HTTP %s for restaurant=%s: %s', exc.code, config.restaurant_id, safe_err)
        return {'ok': False, 'refreshed': False, 'error': safe_err}
    except Exception as exc:
        safe_err = _redact_secrets(str(exc), current_token, app_secret)[:500]
        if hasattr(config, 'last_token_error'):
            config.last_token_error = safe_err
            config.save(update_fields=['last_token_error'])
        logger.error('[WhatsApp Token Refresh] Error for restaurant=%s: %s', config.restaurant_id, safe_err)
        return {'ok': False, 'refreshed': False, 'error': safe_err}


def is_customer_window_open(session: WhatsAppSession | None, now=None) -> bool:
    """
    Return True strictly when a customer's last inbound message happened less than
    24 hours ago (Meta WhatsApp Cloud API 24-hour customer service window).
    """
    last_in = getattr(session, 'last_incoming_message_at', None) if session else None
    if not session or not last_in:
        return False
    ref_now = now or timezone.now()
    elapsed = ref_now - last_in
    return timedelta(seconds=0) <= elapsed < CUSTOMER_SERVICE_WINDOW


def _reset_session_if_expired_60_days(session: WhatsAppSession, now=None) -> None:
    """Reset stale cart, checkout fields, and conversation state after 60+ days of inactivity."""
    if not session.pk or not getattr(session, 'updated_at', None):
        return
    ref_now = now or timezone.now()
    if (ref_now - session.updated_at) >= SESSION_RETENTION_WINDOW:
        _set_if_attr(session, 'cart_json', [])
        _set_if_attr(session, 'state', getattr(WhatsAppSession, 'STATE_IDLE', 'idle'))
        _set_if_attr(session, 'selected_category_id', None)
        _set_if_attr(session, 'order_type', Order.TYPE_DELIVERY)
        _set_if_attr(session, 'delivery_address', '')
        _set_if_attr(session, 'delivery_phone', '')
        _set_if_attr(session, 'last_bot_prompt', '')
        _set_if_attr(session, 'conversation_history', [])


def send_text_message(config: WhatsAppConfig, to_phone: str, body_text: str) -> dict:
    """Send a standard free-form text message via Meta WhatsApp Cloud API."""
    clean_to = _recipient_id(to_phone)
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': clean_to,
        'type': 'text',
        'text': {
            'preview_url': False,
            'body': str(body_text)[:4096],
        },
    }
    return _post_graph_api(config, payload)


def send_template_message(
    config: WhatsAppConfig,
    to_phone: str,
    template_name: str,
    language_code: str = 'en',
    components: list | None = None,
) -> dict:
    """Send a pre-approved Meta WhatsApp template message (allowed outside the 24h window)."""
    clean_to = _recipient_id(to_phone)
    tpl_name = str(template_name or '').strip()
    if not tpl_name:
        return {
            'ok': False,
            'status_code': 0,
            'data': {},
            'error': 'Approved WhatsApp template name is required.',
        }
    template_obj = {
        'name': tpl_name,
        'language': {'code': (language_code or 'en').strip() or 'en'},
    }
    if components:
        template_obj['components'] = components
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': clean_to,
        'type': 'template',
        'template': template_obj,
    }
    return _post_graph_api(config, payload)


def send_session_guarded_message(
    config: WhatsAppConfig,
    session: WhatsAppSession | None,
    to_phone: str,
    body_text: str,
    template_name: str = '',
    template_language: str = 'en',
    template_components: list | None = None,
) -> dict:
    """
    Send a free-form message only when Meta's 24-hour customer service window
    is open; otherwise use an approved template message or block the send safely.
    """
    if is_customer_window_open(session):
        return send_text_message(config, to_phone, body_text)

    effective_template = (
        str(template_name or '').strip()
        or str(getattr(config, 'fallback_template_name', '') or '').strip()
    )
    if effective_template:
        lang = str(
            template_language
            or getattr(config, 'fallback_template_language', '')
            or 'en'
        ).strip()
        return send_template_message(
            config,
            to_phone,
            effective_template,
            language_code=lang,
            components=template_components,
        )

    logger.warning(
        '[WhatsApp 24h Window] Blocked free-form outbound message to %s '
        '(restaurant=%s): 24-hour customer service window closed and no template configured.',
        to_phone,
        getattr(config, 'restaurant_id', None),
    )
    return {
        'ok': False,
        'status_code': 0,
        'window_closed': True,
        'data': {},
        'error': '24-hour customer service window expired; approved WhatsApp template required.',
    }


def send_whatsapp_test_message(
    config: WhatsAppConfig,
    to_phone: str = '',
    custom_text: str = '',
) -> dict:
    """
    Send a verification test message from /dashboard/whatsapp/test/
    to confirm Meta Cloud API credentials and outbound delivery.
    Accepts 1, 2, or 3 arguments safely.
    """
    restaurant = getattr(config, 'restaurant', None)
    target_phone = (
        str(to_phone or '').strip()
        or str(getattr(config, 'test_phone_number', '') or '').strip()
        or str(getattr(restaurant, 'contact_number', '') or '').strip()
    )
    if not target_phone:
        return {
            'ok': False,
            'status_code': 0,
            'data': {},
            'error': 'No recipient phone number provided for test message.',
        }
    restaurant_name = restaurant.name if restaurant else 'MenuFlow'
    body_text = (custom_text or '').strip() or (
        f'✅ *{restaurant_name}* — WhatsApp Cloud API connection test successful! '
        'Reply *Menu* anytime to browse our dishes and place an order.'
    )
    return send_text_message(config, target_phone, body_text)


def send_interactive_buttons(config: WhatsAppConfig, to_phone: str, body_text: str, buttons: list) -> dict:
    """Send up to 3 interactive reply buttons per Meta Cloud API specification."""
    clean_to = _recipient_id(to_phone)
    formatted_buttons = []
    for btn in buttons[:3]:
        if isinstance(btn, dict):
            btn_id = str(btn['id'])[:256]
            btn_title = str(btn['title'])[:20]
        else:
            btn_id = str(btn[0])[:256]
            btn_title = str(btn[1])[:20]
        formatted_buttons.append({
            'type': 'reply',
            'reply': {
                'id': btn_id,
                'title': btn_title,
            },
        })

    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': clean_to,
        'type': 'interactive',
        'interactive': {
            'type': 'button',
            'body': {'text': str(body_text)[:1024]},
            'action': {'buttons': formatted_buttons},
        },
    }
    return _post_graph_api(config, payload)


def send_interactive_list(
    config: WhatsAppConfig,
    to_phone: str,
    body_text: str,
    button_label: str,
    sections: list,
) -> dict:
    """
    Send an interactive list message (max 10 total rows per Meta spec).
    Gracefully falls back to a clean numbered text message if total rows > 10.
    """
    total_rows = sum(len(sec.get('rows', [])) for sec in sections)
    if total_rows > 10:
        lines = [str(body_text), '']
        idx = 1
        for sec in sections:
            sec_title = sec.get('title')
            if sec_title:
                lines.append(f'*{sec_title}*')
            for row in sec.get('rows', []):
                desc = f" — {row['description']}" if row.get('description') else ''
                lines.append(f'{idx}. {row["title"]}{desc}')
                idx += 1
        lines.append('\nReply with the number of your choice (e.g. *1*).')
        return send_text_message(config, to_phone, '\n'.join(lines))

    clean_to = _recipient_id(to_phone)
    formatted_sections = []
    for sec in sections:
        rows_out = []
        for row in sec.get('rows', []):
            row_entry = {
                'id': str(row['id'])[:200],
                'title': str(row['title'])[:24],
            }
            if row.get('description'):
                row_entry['description'] = str(row['description'])[:72]
            rows_out.append(row_entry)
        if rows_out:
            formatted_sections.append({
                'title': str(sec.get('title') or 'Options')[:24],
                'rows': rows_out,
            })

    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': clean_to,
        'type': 'interactive',
        'interactive': {
            'type': 'list',
            'body': {'text': str(body_text)[:1024]},
            'action': {
                'button': str(button_label or 'Select')[:20],
                'sections': formatted_sections,
            },
        },
    }
    return _post_graph_api(config, payload)


def _get_active_categories_with_items(restaurant) -> list:
    """Return active categories having at least one available dish for this restaurant."""
    categories = (
        MenuCategory.objects.filter(restaurant=restaurant, is_active=True)
        .prefetch_related('items')
        .order_by('display_order', 'name')
    )
    active_cats = []
    for cat in categories:
        available_items = [
            item for item in cat.items.all()
            if item.availability_status == MenuItem.STATUS_AVAILABLE
        ]
        if available_items:
            active_cats.append((cat, available_items))
    return active_cats


def _get_available_menu_items(restaurant) -> list[dict]:
    """Build serialized menu catalog strictly scoped to the active tenant."""
    qs = (
        MenuItem.objects.select_related('category')
        .filter(
            restaurant=restaurant,
            category__is_active=True,
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
        .order_by('category__display_order', 'display_order', 'name')
    )
    items = []
    for item in qs:
        items.append({
            'id': item.id,
            'name': item.name,
            'category': item.category.name,
            'price': str(item.effective_price),
            'is_popular': bool(getattr(item, 'is_popular', False)),
            'is_veg': bool(getattr(item, 'is_veg', False)),
            'is_spicy': bool(getattr(item, 'is_spicy', False)),
            'description': (getattr(item, 'description', '') or '')[:120],
        })
    return items


def _recalculate_cart(restaurant, raw_cart: list | None) -> tuple[list[dict], list[dict], Decimal]:
    """
    Validate cart items strictly against DB MenuItem rows scoped to `restaurant`.
    Always calculates unit_price, line_total, and total_amount from DB records.
    Returns: (sanitized_cart_json, create_order_items_payload, total_decimal)
    """
    if not isinstance(raw_cart, list) or not raw_cart:
        return [], [], Decimal('0.00')

    qty_by_id: dict[int, int] = {}
    ordered_ids: list[int] = []
    for entry in raw_cart:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get('id') or entry.get('menu_item_id')
        try:
            item_id = int(raw_id)
            qty = int(entry.get('qty', 1))
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        qty = max(1, min(99, qty))
        if item_id not in qty_by_id:
            ordered_ids.append(item_id)
            qty_by_id[item_id] = qty
        else:
            qty_by_id[item_id] = min(99, qty_by_id[item_id] + qty)

    if not ordered_ids:
        return [], [], Decimal('0.00')

    db_items = MenuItem.objects.filter(
        restaurant=restaurant,
        id__in=ordered_ids,
        availability_status=MenuItem.STATUS_AVAILABLE,
    ).in_bulk()

    sanitized_cart = []
    items_payload = []
    total = Decimal('0.00')
    for item_id in ordered_ids:
        db_item = db_items.get(item_id)
        if not db_item:
            continue
        qty = qty_by_id[item_id]
        unit_price = Decimal(str(db_item.effective_price)).quantize(Decimal('0.01'))
        line_total = (unit_price * qty).quantize(Decimal('0.01'))
        total += line_total
        sanitized_cart.append({
            'id': db_item.id,
            'name': db_item.name,
            'qty': qty,
            'unit_price': str(unit_price),
            'line_total': str(line_total),
        })
        items_payload.append({
            'menu_item_id': db_item.id,
            'quantity': qty,
        })

    return sanitized_cart, items_payload, total.quantize(Decimal('0.01'))


def _format_cart_summary(cart_items: list[dict], total: Decimal | None = None) -> str:
    """Format validated cart lines into a clear WhatsApp summary string."""
    if not cart_items:
        return 'Your cart is currently empty.'
    lines = []
    computed_total = Decimal('0.00')
    for entry in cart_items:
        qty = int(entry.get('qty', 1))
        name = entry.get('name', 'Item')
        line_val = Decimal(str(entry.get('line_total') or entry.get('unit_price') or '0'))
        computed_total += line_val
        lines.append(f'• {qty}x {name} — Rs. {line_val:.2f}')
    grand_total = total if total is not None else computed_total
    lines.append(f'\n*Total:* Rs. {grand_total:.2f}')
    return '\n'.join(lines)


def _format_order_confirmation_summary(
    restaurant,
    cart_items: list[dict],
    total: Decimal,
    order_type: str,
    address: str,
    phone: str,
) -> str:
    type_label = _ORDER_TYPE_LABELS.get(order_type, 'Delivery')
    lines = [
        f'*{restaurant.name}* — 🧾 *Order Summary*',
        '',
        _format_cart_summary(cart_items, total),
        f'*Order Type:* {type_label}',
    ]
    if order_type == Order.TYPE_DELIVERY:
        if address:
            lines.append(f'*Delivery Address:* {address}')
        if phone:
            lines.append(f'*Contact Phone:* {phone}')
    elif order_type == Order.TYPE_DINE_IN and address:
        lines.append(f'*Table:* {address}')
    lines.append('\nPlease confirm your order below or reply *Confirm* / *Cancel*.')
    return '\n'.join(lines)


def _append_history(session: WhatsAppSession, role: str, text: str) -> None:
    if not hasattr(session, 'conversation_history'):
        return
    clean = str(text or '').strip()
    if not clean:
        return
    history = list(getattr(session, 'conversation_history', None) or [])
    history.append({'role': role, 'text': clean[:1200]})
    session.conversation_history = history[-MAX_HISTORY_TURNS:]


def _extract_phone_candidate(text: str) -> str | None:
    match = re.search(r'(\+?\d[\d\s\-()]{6,17}\d)', str(text or ''))
    if not match:
        return None
    digits = re.sub(r'\D', '', match.group(1))
    if 7 <= len(digits) <= 15:
        return match.group(1).strip()[:32]
    return None


def _has_real_phone(phone_str: str) -> bool:
    raw = str(phone_str or '').strip()
    if not raw or raw.startswith('user:'):
        return False
    digits = re.sub(r'\D', '', raw)
    return 7 <= len(digits) <= 15


def _resolve_contact_phone(session: WhatsAppSession) -> str:
    delivery_phone = getattr(session, 'delivery_phone', '') or ''
    if _has_real_phone(delivery_phone):
        return normalize_phone(delivery_phone)
    customer_phone = getattr(session, 'customer_phone', '') or ''
    if _has_real_phone(customer_phone):
        return customer_phone
    return ''


def _send_categories_menu(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    greeting_prefix: str = '',
) -> None:
    restaurant = config.restaurant
    active_cats = _get_active_categories_with_items(restaurant)
    if not active_cats:
        msg = (
            f'*{restaurant.name}*\n'
            'Our digital menu is currently being updated. Please check back shortly!'
        )
        session.state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    welcome = (getattr(config, 'welcome_message', '') or '').strip()
    header = greeting_prefix.strip() or (
        f'*{restaurant.name}* — Welcome!\n'
        + (f'{welcome}\n' if welcome else '')
        + 'Please choose a menu category below:'
    )
    rows = [
        {
            'id': f'cat_{cat.id}',
            'title': cat.name[:24],
            'description': f'{len(items)} dish(es) available'[:72],
        }
        for cat, items in active_cats
    ]
    session.state = getattr(WhatsAppSession, 'STATE_SELECTING_CATEGORY', 'selecting_category')
    _set_if_attr(session, 'selected_category_id', None)
    _set_if_attr(session, 'last_bot_prompt', header)
    _append_history(session, 'assistant', header)
    session.save()
    send_interactive_list(
        config,
        sender_phone,
        body_text=header,
        button_label='View Categories',
        sections=[{'title': 'Menu Categories', 'rows': rows}],
    )


def _send_category_items(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    category: MenuCategory,
) -> None:
    available_items = list(
        MenuItem.objects.filter(
            restaurant=config.restaurant,
            category=category,
            availability_status=MenuItem.STATUS_AVAILABLE,
        ).order_by('display_order', 'name')
    )
    if not available_items:
        msg = f'No items are currently available in *{category.name}*. Please choose another category.'
        session.state = getattr(WhatsAppSession, 'STATE_SELECTING_CATEGORY', 'selecting_category')
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    rows = [
        {
            'id': f'item_{item.id}',
            'title': item.name[:24],
            'description': f'Rs. {item.effective_price:.2f}'[:72],
        }
        for item in available_items
    ]
    prompt = f'*{category.name}* — Select a dish to add to your cart:'
    session.state = getattr(WhatsAppSession, 'STATE_SELECTING_ITEM', 'selecting_item')
    _set_if_attr(session, 'selected_category_id', category.id)
    _set_if_attr(session, 'last_bot_prompt', prompt)
    _append_history(session, 'assistant', prompt)
    session.save()
    send_interactive_list(
        config,
        sender_phone,
        body_text=prompt,
        button_label='Choose Dish',
        sections=[{'title': category.name[:24], 'rows': rows}],
    )


def _send_cart_review(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    prefix: str = '',
) -> None:
    cart_items, _, total = _recalculate_cart(config.restaurant, getattr(session, 'cart_json', []))
    _set_if_attr(session, 'cart_json', cart_items)
    if not cart_items:
        msg = f'*{config.restaurant.name}*\nYour cart is currently empty. Reply *Menu* to browse dishes.'
        session.state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    summary = _format_cart_summary(cart_items, total)
    body = f'{prefix}\n\n{summary}'.strip() if prefix else f'*Your Cart*\n{summary}'
    session.state = getattr(WhatsAppSession, 'STATE_CART_REVIEW', 'cart_review')
    _set_if_attr(session, 'last_bot_prompt', body)
    _append_history(session, 'assistant', body)
    session.save()
    send_interactive_buttons(
        config,
        sender_phone,
        body_text=body[:1024],
        buttons=[
            ('act_add_more', 'Add More Items'),
            ('act_checkout', 'Checkout / Order'),
            ('act_cancel', 'Cancel Order'),
        ],
    )


def _finalize_and_create_order(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
) -> None:
    """
    Re-validate cart from DB under row lock, create the Order + OrderItems atomically,
    clear the session cart, and send the verified receipt.
    """
    restaurant = config.restaurant
    with transaction.atomic():
        locked_session = (
            WhatsAppSession.objects.select_for_update()
            .filter(pk=session.pk, restaurant=restaurant)
            .first()
        )
        if not locked_session:
            return

        cart_items, items_payload, _ = _recalculate_cart(restaurant, getattr(locked_session, 'cart_json', []))
        if not items_payload:
            _set_if_attr(locked_session, 'cart_json', [])
            locked_session.state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
            msg = 'Your cart is empty or items are no longer available. Reply *Menu* to start a new order.'
            _set_if_attr(locked_session, 'last_bot_prompt', msg)
            _append_history(locked_session, 'assistant', msg)
            locked_session.save()
            send_text_message(config, sender_phone, msg)
            return

        order_type = getattr(locked_session, 'order_type', None) or Order.TYPE_DELIVERY
        if order_type not in dict(Order.ORDER_TYPE_CHOICES):
            order_type = Order.TYPE_DELIVERY

        address_val = (getattr(locked_session, 'delivery_address', '') or '').strip()
        if order_type == Order.TYPE_DELIVERY and not address_val:
            locked_session.state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
            msg = 'Please send your delivery address before placing the order.'
            _set_if_attr(locked_session, 'last_bot_prompt', msg)
            _append_history(locked_session, 'assistant', msg)
            locked_session.save()
            send_text_message(config, sender_phone, msg)
            return

        if order_type == Order.TYPE_DINE_IN and not address_val:
            locked_session.state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
            msg = 'Please provide your table number for dine-in.'
            _set_if_attr(locked_session, 'last_bot_prompt', msg)
            _append_history(locked_session, 'assistant', msg)
            locked_session.save()
            send_text_message(config, sender_phone, msg)
            return

        notes = ''
        delivery_phone_val = getattr(locked_session, 'delivery_phone', '') or ''
        if delivery_phone_val and delivery_phone_val != sender_phone:
            notes = f'Contact Phone: {delivery_phone_val}'

        order = create_order(
            restaurant=restaurant,
            customer_name=(sender_name or getattr(locked_session, 'customer_name', '') or 'WhatsApp Customer').strip(),
            customer_phone=sender_phone,
            items_payload=items_payload,
            order_type=order_type,
            customer_address=address_val,
            notes=notes,
            source=Order.SOURCE_WHATSAPP_BOT,
            external_message_id=msg_id or None,
        )

        _set_if_attr(locked_session, 'cart_json', [])
        locked_session.state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
        _set_if_attr(locked_session, 'selected_category_id', None)
        _set_if_attr(locked_session, 'delivery_address', '')
        _set_if_attr(locked_session, 'delivery_phone', '')
        _set_if_attr(locked_session, 'last_bot_prompt', '')
        receipt_lines = [
            f'*{restaurant.name}* — ✅ *Order Received!*',
            f'*Restaurant:* {restaurant.name}',
            f'*Order Code:* {order.order_code}',
            f'*Type:* {_ORDER_TYPE_LABELS.get(order.order_type, order.order_type)}',
        ]
        if order.customer_address:
            label = 'Table' if order.order_type == Order.TYPE_DINE_IN else 'Address'
            receipt_lines.append(f'*{label}:* {order.customer_address}')
        if notes:
            receipt_lines.append(f'*{notes}*')
        receipt_lines.extend([
            '',
            _format_cart_summary(cart_items, order.total_amount),
            '',
            'Thank you for your order! We will keep you updated here.',
        ])
        receipt_text = '\n'.join(receipt_lines)
        _append_history(locked_session, 'assistant', receipt_text)
        locked_session.save()

    send_text_message(config, sender_phone, receipt_text)


def _add_items_to_cart(restaurant, raw_cart: list, item_requests: list[dict], *, replace_qty: bool = False) -> tuple[list[dict], list[dict]]:
    """
    Apply validated item additions or exact quantity updates strictly scoped to `restaurant`.
    Returns (updated_cart_json, added_or_updated_names).
    """
    current_cart, _, _ = _recalculate_cart(restaurant, raw_cart)
    by_id = {entry['id']: dict(entry) for entry in current_cart}
    order_seq = [entry['id'] for entry in current_cart]

    req_ids = [int(req['id']) for req in item_requests if isinstance(req, dict) and req.get('id') is not None]
    db_items = MenuItem.objects.filter(
        restaurant=restaurant,
        id__in=req_ids,
        availability_status=MenuItem.STATUS_AVAILABLE,
    ).in_bulk()

    changed = []
    for req in item_requests:
        if not isinstance(req, dict) or req.get('id') is None:
            continue
        item_id = int(req['id'])
        db_item = db_items.get(item_id)
        if not db_item:
            continue
        try:
            qty = max(1, min(99, int(req.get('qty', 1))))
        except (TypeError, ValueError):
            qty = 1

        if item_id in by_id:
            new_qty = qty if replace_qty else min(99, by_id[item_id]['qty'] + qty)
            by_id[item_id]['qty'] = new_qty
        else:
            order_seq.append(item_id)
            by_id[item_id] = {'id': db_item.id, 'name': db_item.name, 'qty': qty}
        changed.append(f'{qty}x {db_item.name}')

    updated_raw = [by_id[iid] for iid in order_seq]
    sanitized, _, _ = _recalculate_cart(restaurant, updated_raw)
    return sanitized, changed


def _remove_items_from_cart(restaurant, raw_cart: list, item_requests: list[dict]) -> tuple[list[dict], list[str]]:
    """Remove or decrement requested item IDs from cart_json."""
    current_cart, _, _ = _recalculate_cart(restaurant, raw_cart)
    if not current_cart or not item_requests:
        return current_cart, []

    by_id = {entry['id']: dict(entry) for entry in current_cart}
    removed_names = []
    for req in item_requests:
        if not isinstance(req, dict) or req.get('id') is None:
            continue
        try:
            item_id = int(req['id'])
            qty = int(req.get('qty', 99))
        except (TypeError, ValueError):
            continue
        if item_id not in by_id:
            continue
        existing = by_id[item_id]
        removed_names.append(existing['name'])
        remaining = existing['qty'] - qty
        if remaining <= 0:
            del by_id[item_id]
        else:
            existing['qty'] = remaining

    updated_raw = [by_id[entry['id']] for entry in current_cart if entry['id'] in by_id]
    sanitized, _, _ = _recalculate_cart(restaurant, updated_raw)
    return sanitized, removed_names


def _match_menu_items_deterministically(text: str, menu_items: list[dict]) -> list[dict]:
    """
    Offline deterministic matcher used only when Gemini is unconfigured/unavailable.
    Supports exact/substring matches with optional quantities (e.g. '2 crispy zinger').
    """
    cleaned = re.sub(r'\s+', ' ', text.lower()).strip()
    matches = []
    for item in menu_items:
        name_l = item['name'].lower().strip()
        if not name_l:
            continue
        pattern = rf'(?:(\d+)\s*(?:x\s*)?)?\b{re.escape(name_l)}\b'
        found = re.search(pattern, cleaned)
        if found:
            qty = int(found.group(1)) if found.group(1) else 1
            matches.append({'id': item['id'], 'qty': max(1, min(99, qty))})
    return matches


def _deterministic_fallback_parse(
    user_text: str,
    menu_items: list[dict],
    cart_items: list[dict],
    session: WhatsAppSession,
) -> dict:
    """Rule-based backup intent parser when GEMINI_API_KEY is unset or Gemini fails."""
    text = str(user_text or '').strip()
    lower = re.sub(r'\s+', ' ', text.lower()).strip()
    phone = _extract_phone_candidate(text)
    awaiting_confirm_state = getattr(WhatsAppSession, 'STATE_AWAITING_CONFIRMATION', 'awaiting_confirmation')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')

    if lower in {'cancel', 'cancel order', 'clear', 'clear cart', 'band karo', 'nahi chahiye'}:
        return {'intent': 'cancel', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    if lower in {'hi', 'hello', 'hey', 'salam', 'assalam o alaikum', 'aoa', 'start', 'menu', 'show menu'}:
        return {'intent': 'show_menu', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    if lower in {'cart', 'my cart', 'show cart', 'order summary', 'total', 'bill'}:
        return {'intent': 'show_cart', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    if any(kw in lower for kw in ('recommend', 'suggest', 'popular', 'best dish', 'best item', 'special')):
        return {'intent': 'recommend', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    confirm_words = {
        'confirm', 'confirm order', 'yes', 'haan', 'han', 'ji', 'ok',
        'theek hai', 'done', 'place order', 'order it', 'ok order it', 'checkout',
    }
    roman_confirm_phrases = (
        'nhn bs ye han', 'nhi bs ye han', 'nahi bas yehi hain',
        'bs ye hi', 'bas ye hi', 'bas itna hi', 'order confirm',
    )
    if lower in confirm_words or any(phrase in lower for phrase in roman_confirm_phrases):
        if session.state == awaiting_confirm_state or cart_items:
            return {'intent': 'confirm_order', 'items': [], 'delivery_type': None, 'address': None, 'phone': phone, 'reply': ''}

    if lower in {'delivery', 'home delivery'}:
        return {'intent': 'set_delivery_type', 'items': [], 'delivery_type': 'delivery', 'address': None, 'phone': phone, 'reply': ''}
    if lower in {'takeaway', 'take away', 'pickup', 'pick up'}:
        return {'intent': 'set_delivery_type', 'items': [], 'delivery_type': 'takeaway', 'address': None, 'phone': phone, 'reply': ''}
    if lower in {'dine in', 'dine-in', 'dinein', 'dine'}:
        return {'intent': 'set_delivery_type', 'items': [], 'delivery_type': 'dine_in', 'address': None, 'phone': phone, 'reply': ''}

    if any(kw in lower for kw in ('remove', 'delete', 'hatao', 'nikal', 'minus')):
        cart_matches = _match_menu_items_deterministically(text, cart_items)
        if cart_matches:
            for m in cart_matches:
                if 'remove' in lower or 'hatao' in lower or 'delete' in lower:
                    m['qty'] = 99 if not re.search(rf'\b\d+\s+{re.escape(next((c["name"].lower() for c in cart_items if c["id"] == m["id"]), ""))}', lower) else m['qty']
            return {'intent': 'remove_items', 'items': cart_matches, 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}
        if len(cart_items) == 1:
            return {'intent': 'remove_items', 'items': [{'id': cart_items[0]['id'], 'qty': 99}], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}
        return {'intent': 'remove_items', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    item_matches = _match_menu_items_deterministically(text, menu_items)
    if item_matches:
        d_type = None
        if 'delivery' in lower:
            d_type = 'delivery'
        elif 'takeaway' in lower or 'pickup' in lower:
            d_type = 'takeaway'
        elif 'dine' in lower:
            d_type = 'dine_in'
        return {'intent': 'add_items', 'items': item_matches, 'delivery_type': d_type, 'address': None, 'phone': phone, 'reply': ''}

    if session.state == awaiting_addr_state and len(text) >= 2:
        return {'intent': 'set_address', 'items': [], 'delivery_type': None, 'address': text, 'phone': phone, 'reply': ''}

    return {'intent': 'unclear', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}


def _handle_address_or_table_submission(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
    raw_address: str,
    extracted_phone: str | None = None,
    interactive_checkout_direct: bool = False,
) -> None:
    """Validate and save delivery address/phone or dine-in table, then confirm or place order."""
    cart_items, _, total = _recalculate_cart(config.restaurant, getattr(session, 'cart_json', []))
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
    awaiting_confirm_state = getattr(WhatsAppSession, 'STATE_AWAITING_CONFIRMATION', 'awaiting_confirmation')

    if not cart_items:
        msg = 'Your cart is empty. Please choose dishes from our menu before submitting delivery details.'
        session.state = idle_state
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    cleaned_addr = re.sub(r'\s+', ' ', str(raw_address or '')).strip()
    if extracted_phone and not (getattr(session, 'delivery_phone', '') or ''):
        _set_if_attr(session, 'delivery_phone', extracted_phone)

    order_type = getattr(session, 'order_type', Order.TYPE_DELIVERY) or Order.TYPE_DELIVERY
    if order_type == Order.TYPE_DINE_IN:
        if len(cleaned_addr) < 1:
            msg = 'Please enter a valid table number (for example: *Table 4*).'
            session.state = awaiting_addr_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return
        if cleaned_addr.isdigit():
            cleaned_addr = f'Table {cleaned_addr}'
        _set_if_attr(session, 'delivery_address', cleaned_addr[:255])
    else:
        if len(cleaned_addr) < 4:
            msg = 'Please provide a complete delivery address (street, block/sector, landmark).'
            session.state = awaiting_addr_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return
        _set_if_attr(session, 'delivery_address', cleaned_addr[:255])

        if not _resolve_contact_phone(session):
            msg = (
                f'Address saved: *{cleaned_addr[:255]}*.\n'
                'Please share a valid contact phone number (e.g. *0300-1234567*) so our rider can reach you.'
            )
            session.state = awaiting_addr_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

    if interactive_checkout_direct:
        session.save()
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    contact_phone = _resolve_contact_phone(session)
    summary = _format_order_confirmation_summary(
        config.restaurant,
        cart_items,
        total,
        order_type,
        getattr(session, 'delivery_address', '') or '',
        contact_phone,
    )
    session.state = awaiting_confirm_state
    _set_if_attr(session, 'last_bot_prompt', summary)
    _append_history(session, 'assistant', summary)
    session.save()
    send_interactive_buttons(
        config,
        sender_phone,
        body_text=summary[:1024],
        buttons=[
            ('act_confirm_final', 'Confirm Order'),
            ('act_add_more', 'Edit / Add More'),
            ('act_cancel', 'Cancel'),
        ],
    )


def _handle_interactive_action(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
    action_id: str,
) -> None:
    restaurant = config.restaurant
    act = str(action_id or '').strip()
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    order_type_state = getattr(WhatsAppSession, 'STATE_SELECTING_ORDER_TYPE', 'selecting_order_type')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')

    if act.startswith('cat_'):
        try:
            cat_id = int(act[4:])
        except ValueError:
            _send_categories_menu(config, session, sender_phone)
            return
        category = MenuCategory.objects.filter(
            id=cat_id,
            restaurant=restaurant,
            is_active=True,
        ).first()
        if not category:
            _send_categories_menu(config, session, sender_phone)
            return
        _send_category_items(config, session, sender_phone, category)
        return

    if act.startswith('item_'):
        try:
            item_id = int(act[5:])
        except ValueError:
            _send_categories_menu(config, session, sender_phone)
            return
        menu_item = MenuItem.objects.filter(
            id=item_id,
            restaurant=restaurant,
            availability_status=MenuItem.STATUS_AVAILABLE,
        ).first()
        if not menu_item:
            msg = 'Sorry, that item is currently unavailable. Please choose another dish.'
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        updated_cart, _ = _add_items_to_cart(
            restaurant,
            getattr(session, 'cart_json', []),
            [{'id': menu_item.id, 'qty': 1}],
        )
        _set_if_attr(session, 'cart_json', updated_cart)
        _send_cart_review(config, session, sender_phone, prefix=f'Added *{menu_item.name}* to your cart.')
        return

    if act in {'act_add_more', 'act_show_menu'}:
        _send_categories_menu(config, session, sender_phone)
        return

    if act == 'act_cancel':
        _set_if_attr(session, 'cart_json', [])
        session.state = idle_state
        _set_if_attr(session, 'selected_category_id', None)
        _set_if_attr(session, 'delivery_address', '')
        _set_if_attr(session, 'delivery_phone', '')
        msg = f'*{restaurant.name}* — Your cart has been cleared. Reply *Menu* anytime to start again.'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if act == 'act_checkout':
        cart_items, _, total = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
        _set_if_attr(session, 'cart_json', cart_items)
        if not cart_items:
            _send_categories_menu(
                config,
                session,
                sender_phone,
                greeting_prefix=f'*{restaurant.name}* — Your cart is empty! Choose a category first:',
            )
            return
        msg = f'*Checkout*\n{_format_cart_summary(cart_items, total)}\n\nPlease select your order type:'
        session.state = order_type_state
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_interactive_buttons(
            config,
            sender_phone,
            body_text=msg[:1024],
            buttons=[
                ('type_delivery', 'Delivery'),
                ('type_takeaway', 'Takeaway'),
                ('type_dinein', 'Dine-In'),
            ],
        )
        return

    if act == 'type_delivery':
        _set_if_attr(session, 'order_type', Order.TYPE_DELIVERY)
        session.state = awaiting_addr_state
        msg = '[INTERACTIVE] Please reply with your full *Delivery Address*:'
        display_msg = 'Please reply with your full *Delivery Address*:'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', display_msg)
        session.save()
        send_text_message(config, sender_phone, display_msg)
        return

    if act == 'type_dinein':
        _set_if_attr(session, 'order_type', Order.TYPE_DINE_IN)
        session.state = awaiting_addr_state
        msg = '[INTERACTIVE] Please reply with your *Table Number*:'
        display_msg = 'Please reply with your *Table Number*:'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', display_msg)
        session.save()
        send_text_message(config, sender_phone, display_msg)
        return

    if act == 'type_takeaway':
        _set_if_attr(session, 'order_type', Order.TYPE_TAKEAWAY)
        _set_if_attr(session, 'delivery_address', '')
        session.save()
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    if act == 'act_confirm_final':
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    _send_categories_menu(config, session, sender_phone)


def _proceed_checkout_or_prompt_missing(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
    *,
    allow_direct_create: bool = False,
) -> None:
    """
    Validate cart, order type, and delivery/table details.
    Never creates an order if cart is empty or required details are missing.
    Moves to STATE_AWAITING_CONFIRMATION before placing the order unless
    already in STATE_AWAITING_CONFIRMATION (explicit final confirmation).
    """
    restaurant = config.restaurant
    cart_items, _, total = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
    _set_if_attr(session, 'cart_json', cart_items)
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    cart_review_state = getattr(WhatsAppSession, 'STATE_CART_REVIEW', 'cart_review')
    order_type_state = getattr(WhatsAppSession, 'STATE_SELECTING_ORDER_TYPE', 'selecting_order_type')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
    awaiting_confirm_state = getattr(WhatsAppSession, 'STATE_AWAITING_CONFIRMATION', 'awaiting_confirmation')

    if not cart_items:
        msg = f'*{restaurant.name}* — Your cart is empty! Tell me what you would like to order or reply *Menu*.'
        session.state = idle_state
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    order_type = getattr(session, 'order_type', Order.TYPE_DELIVERY) or Order.TYPE_DELIVERY
    delivery_address = getattr(session, 'delivery_address', '') or ''

    if allow_direct_create or session.state == awaiting_confirm_state:
        if order_type == Order.TYPE_DELIVERY:
            if not delivery_address.strip():
                session.state = awaiting_addr_state
                msg = 'Please share your full *Delivery Address* first.'
                _set_if_attr(session, 'last_bot_prompt', msg)
                _append_history(session, 'assistant', msg)
                session.save()
                send_text_message(config, sender_phone, msg)
                return
            if not _resolve_contact_phone(session):
                session.state = awaiting_addr_state
                msg = 'Please share your *contact phone number* (e.g. 0300-1234567) for delivery.'
                _set_if_attr(session, 'last_bot_prompt', msg)
                _append_history(session, 'assistant', msg)
                session.save()
                send_text_message(config, sender_phone, msg)
                return
        elif order_type == Order.TYPE_DINE_IN and not delivery_address.strip():
            session.state = awaiting_addr_state
            msg = 'Please reply with your *Table Number* for dine-in.'
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        session.save()
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    if order_type == Order.TYPE_DELIVERY and not delivery_address.strip():
        if session.state in {cart_review_state, idle_state}:
            msg = f'*Checkout*\n{_format_cart_summary(cart_items, total)}\n\nPlease choose *Delivery*, *Takeaway*, or *Dine-In*:'
            session.state = order_type_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_interactive_buttons(
                config,
                sender_phone,
                body_text=msg[:1024],
                buttons=[
                    ('type_delivery', 'Delivery'),
                    ('type_takeaway', 'Takeaway'),
                    ('type_dinein', 'Dine-In'),
                ],
            )
            return
        session.state = awaiting_addr_state
        msg = 'Please reply with your full *Delivery Address*:'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if order_type == Order.TYPE_DELIVERY and not _resolve_contact_phone(session):
        session.state = awaiting_addr_state
        msg = (
            f'Address noted: *{delivery_address}*.\n'
            'Please share your *contact phone number* (e.g. 0300-1234567) so we can dispatch your delivery.'
        )
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if order_type == Order.TYPE_DINE_IN and not delivery_address.strip():
        session.state = awaiting_addr_state
        msg = 'Please share your *Table Number* for dine-in:'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    summary = _format_order_confirmation_summary(
        restaurant,
        cart_items,
        total,
        order_type,
        delivery_address,
        _resolve_contact_phone(session),
    )
    session.state = awaiting_confirm_state
    _set_if_attr(session, 'last_bot_prompt', summary)
    _append_history(session, 'assistant', summary)
    session.save()
    send_interactive_buttons(
        config,
        sender_phone,
        body_text=summary[:1024],
        buttons=[
            ('act_confirm_final', 'Confirm Order'),
            ('act_add_more', 'Add More'),
            ('act_cancel', 'Cancel'),
        ],
    )


def _apply_parsed_intent(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
    parsed: dict,
    menu_items: list[dict],
) -> None:
    restaurant = config.restaurant
    intent = parsed.get('intent', 'unclear')
    items_req = parsed.get('items') or []
    ext_delivery_type = parsed.get('delivery_type')
    ext_address = parsed.get('address')
    ext_phone = parsed.get('phone')
    ai_reply = (parsed.get('reply') or '').strip()
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    cart_review_state = getattr(WhatsAppSession, 'STATE_CART_REVIEW', 'cart_review')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')

    if ext_delivery_type in {Order.TYPE_DELIVERY, Order.TYPE_TAKEAWAY, Order.TYPE_DINE_IN}:
        _set_if_attr(session, 'order_type', ext_delivery_type)
    if ext_phone and _has_real_phone(ext_phone):
        _set_if_attr(session, 'delivery_phone', ext_phone[:32])
    if ext_address and intent not in {'add_items', 'update_items', 'remove_items', 'out_of_menu', 'off_topic'}:
        if intent in {'set_address', 'set_delivery_type', 'confirm_order'}:
            _set_if_attr(session, 'delivery_address', str(ext_address).strip()[:255])
    elif ext_address and intent == 'add_items' and len(str(ext_address).strip()) >= 4:
        _set_if_attr(session, 'delivery_address', str(ext_address).strip()[:255])

    if intent in {'greet', 'show_menu'}:
        _send_categories_menu(config, session, sender_phone)
        return

    if intent == 'recommend':
        popular = [m for m in menu_items if m.get('is_popular')][:4] or menu_items[:4]
        if not popular:
            msg = f'*{restaurant.name}* — Our menu is currently empty. Please check back soon.'
        elif ai_reply:
            msg = ai_reply
        else:
            lines = [f'*{restaurant.name}* — Popular Recommendations:', '']
            for m in popular:
                lines.append(f"• *{m['name']}* — Rs. {Decimal(str(m['price'])):.2f}")
            lines.append('\nReply with dish names (e.g. *"1 Crispy Zinger"*) to add to your cart!')
            msg = '\n'.join(lines)
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if intent == 'show_cart':
        _send_cart_review(config, session, sender_phone)
        return

    if intent in {'add_items', 'update_items'}:
        replace_mode = intent == 'update_items'
        updated_cart, changed = _add_items_to_cart(
            restaurant,
            getattr(session, 'cart_json', []),
            items_req,
            replace_qty=replace_mode,
        )
        _set_if_attr(session, 'cart_json', updated_cart)
        if not changed:
            msg = ai_reply or 'Which dish from our menu would you like to add? Reply *Menu* to see options.'
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        verb = 'Updated' if replace_mode else 'Added'
        prefix = f"{verb} {', '.join(changed)}."
        _send_cart_review(config, session, sender_phone, prefix=prefix)
        return

    if intent == 'remove_items':
        cart_items, _, total = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
        if not cart_items:
            msg = 'Your cart is already empty. Reply *Menu* to order something!'
            session.state = idle_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        if not items_req:
            msg = ai_reply or (
                'Which item would you like to remove from your cart?\n'
                + _format_cart_summary(cart_items, total)
            )
            session.state = cart_review_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        updated_cart, removed = _remove_items_from_cart(restaurant, cart_items, items_req)
        _set_if_attr(session, 'cart_json', updated_cart)
        if not updated_cart:
            msg = (
                f"Removed {', '.join(removed) or 'item(s)'}. "
                'Your cart is now empty. Reply *Menu* to add dishes.'
            )
            session.state = idle_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        prefix = f"Removed {', '.join(removed)}." if removed else 'Updated your cart.'
        _send_cart_review(config, session, sender_phone, prefix=prefix)
        return

    if intent == 'cancel':
        _set_if_attr(session, 'cart_json', [])
        session.state = idle_state
        _set_if_attr(session, 'selected_category_id', None)
        _set_if_attr(session, 'delivery_address', '')
        _set_if_attr(session, 'delivery_phone', '')
        msg = ai_reply or f'*{restaurant.name}* — Order cancelled and cart cleared. Reply *Menu* anytime!'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if intent == 'set_delivery_type':
        cart_items, _, _ = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
        _set_if_attr(session, 'cart_json', cart_items)
        if not cart_items:
            msg = 'Please add at least one dish to your cart first! Reply *Menu* to view dishes.'
            session.state = idle_state
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        order_type = getattr(session, 'order_type', Order.TYPE_DELIVERY) or Order.TYPE_DELIVERY
        delivery_address = getattr(session, 'delivery_address', '') or ''

        if order_type == Order.TYPE_TAKEAWAY:
            _set_if_attr(session, 'delivery_address', '')
            _proceed_checkout_or_prompt_missing(config, session, sender_phone, sender_name, msg_id)
            return

        if order_type == Order.TYPE_DINE_IN:
            if delivery_address.strip():
                _proceed_checkout_or_prompt_missing(config, session, sender_phone, sender_name, msg_id)
                return
            session.state = awaiting_addr_state
            msg = ai_reply or 'Please reply with your *Table Number* for dine-in:'
            _set_if_attr(session, 'last_bot_prompt', msg)
            _append_history(session, 'assistant', msg)
            session.save()
            send_text_message(config, sender_phone, msg)
            return

        if delivery_address.strip() and _resolve_contact_phone(session):
            _proceed_checkout_or_prompt_missing(config, session, sender_phone, sender_name, msg_id)
            return

        session.state = awaiting_addr_state
        msg = (
            'Please provide a *contact phone number* (e.g. 0300-1234567) for delivery.'
            if delivery_address.strip()
            else (ai_reply or 'Please share your full *Delivery Address* (and contact phone if different):')
        )
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if intent == 'set_address':
        delivery_address = getattr(session, 'delivery_address', '') or ''
        target_addr = ext_address or ''
        if not target_addr and ext_phone and delivery_address.strip():
            target_addr = delivery_address
        _handle_address_or_table_submission(
            config,
            session,
            sender_phone,
            sender_name,
            msg_id,
            target_addr,
            extracted_phone=ext_phone,
            interactive_checkout_direct=False,
        )
        return

    if intent == 'confirm_order':
        _proceed_checkout_or_prompt_missing(config, session, sender_phone, sender_name, msg_id)
        return

    if intent == 'out_of_menu':
        msg = ai_reply or (
            f"Sorry, that item isn't on *{restaurant.name}*'s available menu right now. "
            'Reply *Menu* to see all available dishes.'
        )
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if intent == 'off_topic':
        msg = ai_reply or (
            f"I can only help you browse *{restaurant.name}*'s menu and place an order. "
            'Reply *Menu* to get started!'
        )
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    msg = ai_reply or (
        f"I didn't quite catch that for *{restaurant.name}*. "
        'Reply *Menu* to browse categories, or tell me the exact dish name and quantity.'
    )
    _set_if_attr(session, 'last_bot_prompt', msg)
    _append_history(session, 'assistant', msg)
    session.save()
    send_text_message(config, sender_phone, msg)


def _handle_numbered_reply_if_applicable(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    text: str,
) -> bool:
    """Support numeric selection ('1', '2') when category/item list fell back to numbered text."""
    if not text.isdigit():
        return False
    choice_idx = int(text) - 1
    if choice_idx < 0:
        return False

    selecting_cat_state = getattr(WhatsAppSession, 'STATE_SELECTING_CATEGORY', 'selecting_category')
    selecting_item_state = getattr(WhatsAppSession, 'STATE_SELECTING_ITEM', 'selecting_item')
    selected_cat_id = getattr(session, 'selected_category_id', None)

    if session.state == selecting_cat_state:
        active_cats = _get_active_categories_with_items(config.restaurant)
        if choice_idx < len(active_cats):
            _send_category_items(config, session, sender_phone, active_cats[choice_idx][0])
            return True

    if session.state == selecting_item_state and selected_cat_id:
        items = list(
            MenuItem.objects.filter(
                restaurant=config.restaurant,
                category_id=selected_cat_id,
                availability_status=MenuItem.STATUS_AVAILABLE,
            ).order_by('display_order', 'name')
        )
        if choice_idx < len(items):
            chosen = items[choice_idx]
            updated_cart, _ = _add_items_to_cart(
                config.restaurant,
                getattr(session, 'cart_json', []),
                [{'id': chosen.id, 'qty': 1}],
            )
            _set_if_attr(session, 'cart_json', updated_cart)
            _send_cart_review(config, session, sender_phone, prefix=f'Added *{chosen.name}* to your cart.')
            return True

    return False


def _parse_incoming_timestamp(raw_ts) -> datetime:
    now = timezone.now()
    if raw_ts is None or str(raw_ts).strip() == '':
        return now
    try:
        epoch = int(str(raw_ts).strip())
        parsed = datetime.fromtimestamp(epoch, tz=dt_timezone.utc)
        return parsed if parsed <= now else now
    except (TypeError, ValueError, OSError):
        return now


def handle_incoming_message(
    config: WhatsAppConfig,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
    msg_type: str,
    msg_payload: str,
    base_url: str = '',
    incoming_timestamp=None,
) -> None:
    """
    Main inbound WhatsApp message dispatcher scoped strictly to `(config.restaurant, sender_phone)`.
    Updates the 24-hour customer service window timestamp, cleans stale 60-day sessions,
    and persists session context.
    """
    if not config or not config.is_enabled:
        return

    restaurant = config.restaurant
    session, _ = WhatsAppSession.objects.get_or_create(
        restaurant=restaurant,
        customer_phone=sender_phone,
        defaults={'customer_name': (sender_name or '')[:120]},
    )

    last_msg_id = getattr(session, 'last_message_id', '') or ''
    if msg_id and last_msg_id == msg_id:
        logger.info('[WhatsApp Service] Duplicate msg_id ignored in session: %s', msg_id)
        return

    incoming_dt = _parse_incoming_timestamp(incoming_timestamp)
    _reset_session_if_expired_60_days(session, now=incoming_dt)

    if msg_id:
        _set_if_attr(session, 'last_message_id', msg_id[:120])
    if sender_name and not (getattr(session, 'customer_name', '') or ''):
        _set_if_attr(session, 'customer_name', sender_name[:120])
    _set_if_attr(session, 'last_incoming_message_at', incoming_dt)

    if msg_type == 'interactive' or msg_type == 'button':
        _append_history(session, 'user', f'[button/list] {msg_payload}')
        _handle_interactive_action(config, session, sender_phone, sender_name, msg_id, msg_payload)
        return

    raw_text = str(msg_payload or '').strip()
    if not raw_text:
        session.save()
        _send_categories_menu(config, session, sender_phone)
        return

    _append_history(session, 'user', raw_text)
    lower = re.sub(r'\s+', ' ', raw_text.lower()).strip()

    slug_l = restaurant.slug.lower()
    if lower in {'hi', 'hello', 'hey', 'menu', 'start', f'hi {slug_l}', f'hello {slug_l}', f'hey {slug_l}'}:
        _send_categories_menu(config, session, sender_phone)
        return

    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
    last_bot_prompt = getattr(session, 'last_bot_prompt', '') or ''
    if (
        session.state == awaiting_addr_state
        and str(last_bot_prompt).startswith('[INTERACTIVE]')
        and lower not in {'cancel', 'cancel order', 'menu'}
    ):
        _handle_address_or_table_submission(
            config,
            session,
            sender_phone,
            sender_name,
            msg_id,
            raw_text,
            extracted_phone=_extract_phone_candidate(raw_text),
            interactive_checkout_direct=True,
        )
        return

    if _handle_numbered_reply_if_applicable(config, session, sender_phone, lower):
        return

    menu_items = _get_available_menu_items(restaurant)
    cart_items, _, _ = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
    _set_if_attr(session, 'cart_json', cart_items)

    awaiting_confirm_state = getattr(WhatsAppSession, 'STATE_AWAITING_CONFIRMATION', 'awaiting_confirmation')
    delivery_address = getattr(session, 'delivery_address', '') or ''
    parsed = parse_whatsapp_message(
        user_text=raw_text,
        restaurant_name=restaurant.name,
        menu_items=menu_items,
        cart_items=cart_items,
        conversation_history=getattr(session, 'conversation_history', []),
        current_state=session.state,
        has_cart_items=bool(cart_items),
        last_bot_prompt=last_bot_prompt,
        delivery_type=getattr(session, 'order_type', None) if delivery_address or session.state in {
            awaiting_addr_state,
            awaiting_confirm_state,
        } else None,
        known_address=delivery_address,
        known_phone=_resolve_contact_phone(session),
    )

    if not parsed or parsed.get('intent') == 'fallback':
        parsed = _deterministic_fallback_parse(raw_text, menu_items, cart_items, session)

    _apply_parsed_intent(
        config=config,
        session=session,
        sender_phone=sender_phone,
        sender_name=sender_name,
        msg_id=msg_id,
        parsed=parsed,
        menu_items=menu_items,
    )


def send_order_status_notification(config: WhatsAppConfig, order: Order) -> dict:
    """
    Notify the WhatsApp customer when order status changes on the restaurant dashboard.

    Enforces Meta's 24-hour customer service window when a timestamped session exists:
    - If `session.last_incoming_message_at` is expired (>= 24h), free-form text is blocked
      and an approved template (`config.fallback_template_name`) is sent if configured.
    - Never throws unhandled exceptions so dashboard transitions remain atomic & safe.
    """
    if not config or not config.is_enabled:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'WhatsApp config is disabled.'}

    restaurant = getattr(order, 'restaurant', None) or config.restaurant
    phone = str(getattr(order, 'customer_phone', '') or '').strip()
    if not phone:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'Order has no customer phone.'}

    status_messages = {
        Order.STATUS_CONFIRMED: f'✅ *{restaurant.name}* — Your order *{order.order_code}* has been confirmed and sent to the kitchen!',
        Order.STATUS_PREPARING: f'👨‍🍳 *{restaurant.name}* — Your order *{order.order_code}* is now being prepared.',
        Order.STATUS_READY: f'🛎️ *{restaurant.name}* — Your order *{order.order_code}* is ready!',
        Order.STATUS_COMPLETED: f'🎉 *{restaurant.name}* — Your order *{order.order_code}* is completed. Enjoy your meal!',
        Order.STATUS_CANCELLED: f'❌ *{restaurant.name}* — Your order *{order.order_code}* has been cancelled. Please contact the restaurant for details.',
    }
    body_text = status_messages.get(
        order.status,
        f'ℹ️ *{restaurant.name}* — Update for order *{order.order_code}*: Status is now *{order.status}*.',
    )

    candidates = [phone]
    norm = normalize_phone(phone)
    if norm and norm not in candidates:
        candidates.append(norm)

    session = (
        WhatsAppSession.objects.filter(restaurant=restaurant, customer_phone__in=candidates)
        .order_by('-updated_at')
        .first()
    )

    try:
        last_in = getattr(session, 'last_incoming_message_at', None) if session else None
        if session and last_in is not None and not is_customer_window_open(session):
            tpl_name = str(getattr(config, 'fallback_template_name', '') or '').strip()
            if tpl_name:
                lang = str(getattr(config, 'fallback_template_language', '') or 'en').strip()
                components = [
                    {
                        'type': 'body',
                        'parameters': [
                            {'type': 'text', 'text': restaurant.name},
                            {'type': 'text', 'text': order.order_code},
                            {'type': 'text', 'text': order.get_status_display()},
                        ],
                    }
                ]
                return send_template_message(config, phone, tpl_name, language_code=lang, components=components)
            logger.warning(
                '[WhatsApp Status Notify] Skipped free-form status message for order %s: '
                '24-hour customer service window closed.',
                order.order_code,
            )
            return {
                'ok': False,
                'status_code': 0,
                'window_closed': True,
                'data': {},
                'error': '24-hour customer service window expired; approved WhatsApp template required.',
            }

        return send_text_message(config, phone, body_text)
    except Exception as exc:
        logger.exception('[WhatsApp Status Notify] Failed safely for order %s: %s', order.order_code, exc)
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': str(exc)}