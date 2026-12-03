"""
Meta WhatsApp Cloud API service and multi-tenant ordering engine.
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
from difflib import SequenceMatcher

from django.db import transaction
from django.utils import timezone

from menus.ai_parser import parse_whatsapp_message
from menus.models import MenuCategory, MenuItem, Order, WhatsAppConfig, WhatsAppSession
from menus.services.order_service import create_order, normalize_phone

logger = logging.getLogger(__name__)

CUSTOMER_SERVICE_WINDOW = timedelta(hours=24)
SESSION_RETENTION_WINDOW = timedelta(days=60)
MAX_HISTORY_TURNS = 14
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
    raw = str(raw_phone_or_id or '').strip()
    if not raw:
        return ''
    if raw.startswith('user:'):
        return raw[5:].strip()
    return normalize_phone(raw)


def _post_graph_api(config: WhatsAppConfig, payload: dict) -> dict:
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
    except Exception as exc:
        safe_err = _redact_secrets(str(exc), current_token, app_secret)[:500]
        if hasattr(config, 'last_token_error'):
            config.last_token_error = safe_err
            config.save(update_fields=['last_token_error'])
        return {'ok': False, 'refreshed': False, 'error': safe_err}


def is_customer_window_open(session: WhatsAppSession | None, now=None) -> bool:
    last_in = getattr(session, 'last_incoming_message_at', None) if session else None
    if not session or not last_in:
        return False
    ref_now = now or timezone.now()
    elapsed = ref_now - last_in
    return timedelta(seconds=0) <= elapsed < CUSTOMER_SERVICE_WINDOW


def _reset_session_if_expired_60_days(session: WhatsAppSession, now=None) -> None:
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
    clean_to = _recipient_id(to_phone)
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': clean_to,
        'type': 'text',
        'text': {
            'preview_url': True,
            'body': str(body_text)[:4096],
        },
    }
    return _post_graph_api(config, payload)


def send_typing_indicator(config: WhatsAppConfig, message_id: str) -> dict:
    """
    Mark an incoming WhatsApp message as read and display the typing indicator
    while the bot prepares its reply. Fails safely without blocking replies.
    """
    clean_id = str(message_id or '').strip()
    if not clean_id:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'Missing message_id.'}

    payload = {
        'messaging_product': 'whatsapp',
        'status': 'read',
        'message_id': clean_id,
        'typing_indicator': {
            'type': 'text',
        },
    }
    try:
        return _post_graph_api(config, payload)
    except Exception as exc:
        logger.warning('[WhatsApp Typing Indicator] Failed safely for msg_id=%s: %s', clean_id, exc)
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': str(exc)}


def send_template_message(
    config: WhatsAppConfig,
    to_phone: str,
    template_name: str,
    language_code: str = 'en',
    components: list | None = None,
) -> dict:
    clean_to = _recipient_id(to_phone)
    tpl_name = str(template_name or '').strip()
    if not tpl_name:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'Approved WhatsApp template name is required.'}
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
    restaurant = getattr(config, 'restaurant', None)
    target_phone = (
        str(to_phone or '').strip()
        or str(getattr(config, 'test_phone_number', '') or '').strip()
        or str(getattr(restaurant, 'contact_number', '') or '').strip()
    )
    if not target_phone:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'No recipient phone number provided.'}
    restaurant_name = restaurant.name if restaurant else 'MenuFlow'
    body_text = (custom_text or '').strip() or (
        f'*{restaurant_name}* — WhatsApp test ok.'
    )
    return send_text_message(config, target_phone, body_text)


def send_interactive_buttons(config: WhatsAppConfig, to_phone: str, body_text: str, buttons: list) -> dict:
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
            'reply': {'id': btn_id, 'title': btn_title},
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
                lines.append(f'*{idx}.* {row["title"]}{desc}')
                idx += 1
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
                'title': str(sec.get('title') or 'Menu')[:24],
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


def _detect_language_mode(text: str, session: WhatsAppSession) -> str:
    cleaned = re.sub(r'\s+', ' ', str(text or '').strip().lower())
    if re.search(r'[\u0600-\u06FF]', cleaned):
        lang = 'ur'
    else:
        urdu_markers = {
            'mujhe', 'mjhe', 'chahiye', 'chaiye', 'chae', 'kya', 'kia', 'hai', 'hain',
            'nhi', 'nhn', 'nahi', 'btao', 'batao', 'dikhao', 'dekhao', 'bhej', 'bhejein',
            'krna', 'karna', 'order', 'apna', 'naam', 'pata', 'address', 'sirf', 'bas', 'bs',
            'aur', 'ek', 'do', 'teen', 'theek', 'shukriya', 'salam', 'bhi', 'kro', 'karo',
        }
        tokens = set(re.findall(r'[a-z]+', cleaned))
        if tokens & urdu_markers:
            lang = 'ur'
        elif tokens:
            english_markers = {
                'hi', 'hello', 'hey', 'menu', 'want', 'need', 'order', 'add', 'remove',
                'cancel', 'confirm', 'checkout', 'address', 'name', 'please', 'thanks', 'also',
            }
            if tokens & english_markers or len(tokens) >= 2:
                lang = 'en'
            else:
                lang = getattr(session, 'preferred_language', None) or 'en'
        else:
            lang = getattr(session, 'preferred_language', None) or 'en'

    _set_if_attr(session, 'preferred_language', lang)
    return lang


def _get_active_categories_with_items(restaurant) -> list:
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


def _build_menu_link(restaurant, sender_phone: str, base_url: str = '') -> str:
    clean_base = str(base_url or os.getenv('PUBLIC_BASE_URL') or os.getenv('SITE_URL') or '').rstrip('/')
    path = restaurant.get_public_menu_url()
    sep = '&' if '?' in path else '?'
    encoded_wa = urllib.parse.quote(str(sender_phone or '').strip())
    full_path = f'{path}{sep}wa={encoded_wa}&select=1'
    if clean_base:
        return f'{clean_base}{full_path}'
    return full_path


def _build_menu_catalog_and_sections(restaurant, lang: str) -> tuple[str, list[dict], list[dict]]:
    active_cats = _get_active_categories_with_items(restaurant)
    flat_items = []
    lines = [f'*{restaurant.name}* — *Menu*', '']
    sections = []
    idx = 1

    for cat, items in active_cats:
        lines.append(f'*{cat.name}:*')
        sec_rows = []
        for item in items:
            price_val = Decimal(str(item.effective_price)).quantize(Decimal('0.01'))
            lines.append(f'*{idx}.* {item.name} — PKR {price_val}')
            flat_items.append({
                'num': idx,
                'id': item.id,
                'name': item.name,
                'category': cat.name,
                'price': str(price_val),
            })
            sec_rows.append({
                'id': f'item_{item.id}',
                'title': item.name[:24],
                'description': f'#{idx} • PKR {price_val}'[:72],
            })
            idx += 1
        if sec_rows:
            sections.append({
                'title': cat.name[:24],
                'rows': sec_rows,
            })
        lines.append('')

    lines.append('Number ya naam bhejein.' if lang == 'ur' else 'Send item number or name.')
    return '\n'.join(lines).strip(), flat_items, sections


def _recalculate_cart(restaurant, raw_cart: list | None) -> tuple[list[dict], list[dict], Decimal]:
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


def _format_cart_summary(cart_items: list[dict], total: Decimal | None = None, lang: str = 'en') -> str:
    if not cart_items:
        return 'Cart khali hai.' if lang == 'ur' else 'Cart is empty.'
    lines = []
    computed_total = Decimal('0.00')
    for entry in cart_items:
        qty = int(entry.get('qty', 1))
        name = entry.get('name', 'Item')
        line_val = Decimal(str(entry.get('line_total') or entry.get('unit_price') or '0'))
        computed_total += line_val
        lines.append(f'• {qty}x {name} — Rs. {line_val:.2f}')
    grand_total = total if total is not None else computed_total
    total_lbl = 'Total' if lang != 'ur' else 'Kul Total'
    lines.append(f'\n*{total_lbl}:* Rs. {grand_total:.2f}')
    return '\n'.join(lines)


def _format_order_confirmation_summary(
    restaurant,
    cart_items: list[dict],
    total: Decimal,
    order_type: str,
    address: str,
    phone: str,
    lang: str = 'en',
) -> str:
    type_label = _ORDER_TYPE_LABELS.get(order_type, 'Delivery')
    lines = [
        f'*{restaurant.name}* — *Summary*',
        '',
        _format_cart_summary(cart_items, total, lang=lang),
        f'*Type:* {type_label}',
    ]
    if order_type == Order.TYPE_DELIVERY:
        if address:
            lines.append(f'*Address:* {address}')
        if phone:
            lines.append(f'*Phone:* {phone}')
    elif order_type == Order.TYPE_DINE_IN and address:
        lines.append(f'*Table:* {address}')
    lines.append('\n*Confirm* ya *Cancel* bhejein.' if lang == 'ur' else '\nReply *Confirm* or *Cancel*.')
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


def _send_menu_and_link(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    base_url: str = '',
    greeting_prefix: str = '',
) -> None:
    restaurant = config.restaurant
    lang = getattr(session, 'preferred_language', None) or 'en'
    catalog_text, _, sections = _build_menu_catalog_and_sections(restaurant, lang)
    menu_url = _build_menu_link(restaurant, sender_phone, base_url=base_url)

    header = greeting_prefix.strip() or f'*{restaurant.name}*'
    link_line = f'\n\n*Link:* {menu_url}' if menu_url else ''
    msg_body = f'{header}\n{catalog_text}{link_line}'.strip()

    session.state = getattr(WhatsAppSession, 'STATE_SELECTING_ITEM', 'selecting_item')
    _set_if_attr(session, 'selected_category_id', None)
    _set_if_attr(session, 'last_bot_prompt', msg_body[:1024])
    _append_history(session, 'assistant', msg_body[:1200])
    session.save()

    send_text_message(config, sender_phone, msg_body)

    total_rows = sum(len(sec.get('rows', [])) for sec in sections)
    if 0 < total_rows <= 10:
        send_interactive_list(
            config,
            sender_phone,
            body_text='Item chunein:' if lang == 'ur' else 'Pick an item:',
            button_label='Menu Options',
            sections=sections,
        )


def apply_checkbox_items_from_web(
    config: WhatsAppConfig,
    sender_phone: str,
    selected_items: list[dict],
) -> dict:
    if not config or not config.is_enabled:
        return {'ok': False, 'error': 'WhatsApp ordering is not enabled for this restaurant.'}

    restaurant = config.restaurant
    session, _ = WhatsAppSession.objects.get_or_create(
        restaurant=restaurant,
        customer_phone=sender_phone,
    )
    lang = getattr(session, 'preferred_language', None) or 'en'

    updated_cart, _ = _add_items_to_cart(
        restaurant,
        [],
        selected_items,
        replace_qty=True,
        replace_cart=True,
    )
    if not updated_cart:
        return {'ok': False, 'error': 'Please select at least one available item.'}

    _, _, total = _recalculate_cart(restaurant, updated_cart)
    summary = _format_cart_summary(updated_cart, total, lang=lang)

    prompt_display = (
        f'*{restaurant.name}*\n\n{summary}\n\nApna *Name* aur *Address* bhejein (e.g. *Ali, House 12*):'
        if lang == 'ur'
        else f'*{restaurant.name}*\n\n{summary}\n\nSend *Name* and *Address* (e.g. *Ali, House 12*):'
    )

    _set_if_attr(session, 'cart_json', updated_cart)
    _set_if_attr(session, 'order_type', Order.TYPE_DELIVERY)
    session.state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
    _set_if_attr(session, 'last_bot_prompt', f'[INTERACTIVE] {prompt_display}')
    _set_if_attr(session, 'last_incoming_message_at', timezone.now())
    _append_history(session, 'assistant', prompt_display)
    session.save()

    res = send_text_message(config, sender_phone, prompt_display)
    if not res.get('ok'):
        return {'ok': False, 'error': res.get('error') or 'Failed to send WhatsApp message.'}
    return {'ok': True, 'message': 'Sent to WhatsApp. Enter Name and Address.'}


def _send_cart_review(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    prefix: str = '',
) -> None:
    lang = getattr(session, 'preferred_language', None) or 'en'
    cart_items, _, total = _recalculate_cart(config.restaurant, getattr(session, 'cart_json', []))
    _set_if_attr(session, 'cart_json', cart_items)
    if not cart_items:
        msg = 'Cart khali hai. *Menu* bhejein.' if lang == 'ur' else 'Cart is empty. Reply *Menu*.'
        session.state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    summary = _format_cart_summary(cart_items, total, lang=lang)
    body = f'{prefix}\n\n{summary}'.strip() if prefix else summary
    session.state = getattr(WhatsAppSession, 'STATE_CART_REVIEW', 'cart_review')
    _set_if_attr(session, 'last_bot_prompt', body)
    _append_history(session, 'assistant', body)
    session.save()
    send_interactive_buttons(
        config,
        sender_phone,
        body_text=body[:1024],
        buttons=[
            ('act_add_more', 'Add More'),
            ('act_checkout', 'Order Now'),
            ('act_cancel', 'Cancel'),
        ],
    )


def _finalize_and_create_order(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
) -> None:
    restaurant = config.restaurant
    lang = getattr(session, 'preferred_language', None) or 'en'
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
            msg = 'Cart khali hai. *Menu* bhejein.' if lang == 'ur' else 'Cart is empty. Reply *Menu*.'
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
            msg = (
                'Apna *Name* aur *Address* bhejein (e.g. *Ali, House 12*).'
                if lang == 'ur'
                else 'Send *Name* and *Address* (e.g. *Ali, House 12*).'
            )
            _set_if_attr(locked_session, 'last_bot_prompt', msg)
            _append_history(locked_session, 'assistant', msg)
            locked_session.save()
            send_text_message(config, sender_phone, msg)
            return

        notes = ''
        delivery_phone_val = getattr(locked_session, 'delivery_phone', '') or ''
        if delivery_phone_val and delivery_phone_val != sender_phone:
            notes = f'Contact Phone: {delivery_phone_val}'

        customer_name_val = (
            getattr(locked_session, 'customer_name', '')
            or sender_name
            or 'WhatsApp Customer'
        ).strip()

        order = create_order(
            restaurant=restaurant,
            customer_name=customer_name_val,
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
            f'*{restaurant.name}* — *Order Booked!*',
            f'*Code:* {order.order_code}',
            f'*Name:* {order.customer_name}',
        ]
        if order.customer_address:
            receipt_lines.append(f'*Address:* {order.customer_address}')
        receipt_lines.extend([
            '',
            _format_cart_summary(cart_items, order.total_amount, lang=lang),
            '',
            'Shukriya!' if lang == 'ur' else 'Thank you!',
        ])
        receipt_text = '\n'.join(receipt_lines)
        _append_history(locked_session, 'assistant', receipt_text)
        locked_session.save()

    send_text_message(config, sender_phone, receipt_text)


def _add_items_to_cart(
    restaurant,
    raw_cart: list,
    item_requests: list[dict],
    *,
    replace_qty: bool = False,
    replace_cart: bool = False,
) -> tuple[list[dict], list[dict]]:
    base_cart = [] if replace_cart else raw_cart
    current_cart, _, _ = _recalculate_cart(restaurant, base_cart)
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
            new_qty = qty if (replace_qty or replace_cart) else min(99, by_id[item_id]['qty'] + qty)
            by_id[item_id]['qty'] = new_qty
        else:
            order_seq.append(item_id)
            by_id[item_id] = {'id': db_item.id, 'name': db_item.name, 'qty': qty}
        changed.append(f'{qty}x {db_item.name}')

    updated_raw = [by_id[iid] for iid in order_seq]
    sanitized, _, _ = _recalculate_cart(restaurant, updated_raw)
    return sanitized, changed


def _remove_items_from_cart(restaurant, raw_cart: list, item_requests: list[dict]) -> tuple[list[dict], list[str]]:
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


def _extract_qty_from_chunk(chunk_text: str) -> int:
    num_words = {
        'one': 1, 'ek': 1, 'aik': 1, 'a': 1, 'an': 1,
        'two': 2, 'do': 2,
        'three': 3, 'teen': 3,
        'four': 4, 'char': 4,
        'five': 5, 'panch': 5,
    }
    m = re.search(
        r'(?:^|\b)(\d+|one|ek|aik|two|do|three|teen|four|char|five|panch)\s*(?:x\b|\b)',
        chunk_text.lower(),
    )
    if not m or not m.group(1):
        return 1
    raw_q = m.group(1).lower()
    if raw_q.isdigit():
        return max(1, min(99, int(raw_q)))
    return num_words.get(raw_q, 1)


def _split_order_chunks(cleaned_text: str) -> list[str]:
    """
    Split a multi-item customer sentence on commas, newlines, 'and', 'aur', 'nad', 'plus',
    while preserving item names containing '&' (e.g., 'Student Burger & Fries Deal').
    """
    text = re.sub(r'^(?:nhn|nhi|nahi|no)\b[\s,:-]*', '', cleaned_text, flags=re.IGNORECASE).strip()
    parts = re.split(r'\s*(?:,|\n|\+|\b(?:and|aur|nad|plus|with|bhi)\b)\s*', text, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p and p.strip()]


def _match_single_chunk_to_item(chunk: str, menu_items: list[dict]) -> tuple[dict | None, int, float]:
    stop_words = {
        'no', 'nhn', 'nhi', 'nahi', 'i', 'need', 'want', 'mujhe', 'mjhe', 'chahiye', 'chae', 'chaiye',
        'aur', 'and', 'nad', 'pls', 'please', 'order', 'only', 'sirf', 'bas', 'bs',
        'ek', 'aik', 'do', 'teen', 'char', 'panch', 'one', 'two', 'three', 'four', 'five',
        'the', 'a', 'an', 'bhi', 'add', 'kro', 'karo', 'deal', 'combo',
    }
    chunk_l = re.sub(r'\s+', ' ', chunk.lower()).strip()
    qty = _extract_qty_from_chunk(chunk_l)

    # 1. Exact substring match first
    for item in menu_items:
        name_l = item['name'].lower().strip()
        if name_l and re.search(rf'\b{re.escape(name_l)}\b', chunk_l):
            return item, qty, 100.0

    # 2. Token + typo-tolerant fuzzy match on the chunk
    raw_tokens = re.findall(r'[a-z0-9]+', chunk_l)
    tokens = [w for w in raw_tokens if len(w) >= 3 and w not in stop_words]
    if not tokens:
        return None, qty, 0.0

    best_item = None
    best_score = 0.0

    for item in menu_items:
        item_name_l = item['name'].lower().strip()
        item_tokens = [t for t in re.findall(r'[a-z0-9]+', item_name_l) if len(t) >= 3 and t not in {'deal', 'combo', 'the', 'and'}]
        if not item_tokens:
            item_tokens = [t for t in re.findall(r'[a-z0-9]+', item_name_l) if len(t) >= 3]
        if not item_tokens:
            continue

        matched_hits = 0
        ratio_sum = 0.0
        for ut in tokens:
            best_tok_ratio = 0.0
            for it in item_tokens:
                if ut == it:
                    best_tok_ratio = 1.0
                elif len(ut) >= 4 and (ut in it or it in ut):
                    best_tok_ratio = max(best_tok_ratio, 0.92)
                else:
                    r = SequenceMatcher(None, ut, it).ratio()
                    if r >= 0.72:
                        best_tok_ratio = max(best_tok_ratio, r)
            if best_tok_ratio >= 0.72:
                matched_hits += 1
                ratio_sum += best_tok_ratio

        if matched_hits == 0:
            continue

        # Coverage bonus prevents "duo burger" from matching "Duo Smash Combo" over "Duo Burger & Wings Combo"
        coverage = matched_hits / max(len(item_tokens), len(tokens))
        full_ratio = SequenceMatcher(None, ' '.join(tokens), ' '.join(item_tokens)).ratio()
        score = (matched_hits * 2.0) + ratio_sum + coverage + full_ratio

        if score > best_score:
            best_score = score
            best_item = item

    return best_item, qty, best_score


def _match_menu_items_deterministically(text: str, menu_items: list[dict]) -> list[dict]:
    cleaned = re.sub(r'\s+', ' ', text.lower()).strip()
    if not cleaned:
        return []

    chunks = _split_order_chunks(cleaned)
    if not chunks:
        chunks = [cleaned]

    qty_by_id: dict[int, int] = {}
    ordered_ids: list[int] = []

    for chunk in chunks:
        matched_item, qty, score = _match_single_chunk_to_item(chunk, menu_items)
        if matched_item and score >= 2.2:
            iid = matched_item['id']
            if iid not in qty_by_id:
                ordered_ids.append(iid)
                qty_by_id[iid] = qty
            else:
                qty_by_id[iid] = min(99, qty_by_id[iid] + qty)

    if ordered_ids:
        return [{'id': iid, 'qty': qty_by_id[iid]} for iid in ordered_ids]

    # Fallback: scan full text for any exact menu item names
    matches = []
    seen_ids = set()
    for item in menu_items:
        name_l = item['name'].lower().strip()
        if not name_l:
            continue
        pattern = rf'(?:(\d+)\s*(?:x\s*)?)?\b{re.escape(name_l)}\b'
        found = re.search(pattern, cleaned)
        if found and item['id'] not in seen_ids:
            qty = int(found.group(1)) if found.group(1) else 1
            matches.append({'id': item['id'], 'qty': max(1, min(99, qty))})
            seen_ids.add(item['id'])
    return matches


def _is_greeting_or_menu_typo(text: str, restaurant_slug: str = '') -> bool:
    cleaned = re.sub(r'[^a-z0-9\s]', ' ', str(text or '').lower()).strip()
    cleaned = re.sub(r'\s+', ' ', cleaned)
    if not cleaned:
        return True
    slug_l = str(restaurant_slug or '').lower().strip()
    exact = {'hi', 'hii', 'hiii', 'hello', 'helo', 'hllo', 'hey', 'hy', 'salam', 'aoa', 'menu', 'menue', 'mnu', 'browse', 'start'}
    if cleaned in exact or (slug_l and cleaned in {f'hi {slug_l}', f'hello {slug_l}', f'hey {slug_l}'}):
        return True
    first_word = cleaned.split()[0]
    if len(cleaned.split()) <= 2:
        for target in ('hello', 'menu', 'browse', 'salam'):
            if SequenceMatcher(None, first_word, target).ratio() >= 0.72:
                return True
    return False


def _is_replace_cart_phrase(text: str) -> bool:
    lower = re.sub(r'\s+', ' ', str(text or '').lower()).strip()
    if re.match(r'^(?:nhn|nhi|nahi|no)\b', lower):
        return True
    replace_markers = (
        'no i need', 'no i want', 'only ', 'sirf ', 'bas ', 'bs ',
        'replace', 'change to', 'instead',
    )
    return any(m in lower for m in replace_markers)


def _should_keep_existing_cart(text: str, session: WhatsAppSession) -> bool:
    lower = re.sub(r'\s+', ' ', str(text or '').lower()).strip()
    if _is_replace_cart_phrase(lower):
        return False
    append_markers = ('bhi', 'aur', 'ek aur', 'also', 'add more', 'plus', 'and ')
    if any(m in lower for m in append_markers):
        return True
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    return getattr(session, 'state', idle_state) != idle_state


def _deterministic_fallback_parse(
    user_text: str,
    menu_items: list[dict],
    cart_items: list[dict],
    session: WhatsAppSession,
    restaurant_slug: str = '',
) -> dict:
    text = str(user_text or '').strip()
    lower = re.sub(r'\s+', ' ', text.lower()).strip()
    phone = _extract_phone_candidate(text)
    awaiting_confirm_state = getattr(WhatsAppSession, 'STATE_AWAITING_CONFIRMATION', 'awaiting_confirmation')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')

    if lower in {'cancel', 'cancel order', 'clear', 'clear cart', 'band karo', 'nahi chahiye', 'nhn chahiye'}:
        return {'intent': 'cancel', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    if _is_greeting_or_menu_typo(lower, restaurant_slug=restaurant_slug):
        return {'intent': 'show_menu', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    if lower in {'cart', 'my cart', 'show cart', 'order summary', 'total', 'bill'}:
        return {'intent': 'show_cart', 'items': [], 'delivery_type': None, 'address': None, 'phone': None, 'reply': ''}

    confirm_words = {
        'confirm', 'confirm order', 'yes', 'haan', 'han', 'ji', 'ok',
        'theek hai', 'done', 'place order', 'order it', 'ok order it', 'checkout',
    }
    if lower in confirm_words and (session.state == awaiting_confirm_state or cart_items):
        return {'intent': 'confirm_order', 'items': [], 'delivery_type': None, 'address': None, 'phone': phone, 'reply': ''}

    item_matches = _match_menu_items_deterministically(text, menu_items)
    if item_matches:
        keep_cart = _should_keep_existing_cart(text, session)
        intent_name = 'add_items' if keep_cart else 'update_items'
        return {'intent': intent_name, 'items': item_matches, 'delivery_type': None, 'address': None, 'phone': phone, 'reply': ''}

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
    lang = getattr(session, 'preferred_language', None) or 'en'
    cart_items, _, total = _recalculate_cart(config.restaurant, getattr(session, 'cart_json', []))
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
    awaiting_confirm_state = getattr(WhatsAppSession, 'STATE_AWAITING_CONFIRMATION', 'awaiting_confirmation')

    if not cart_items:
        msg = 'Cart khali hai. *Menu* bhejein.' if lang == 'ur' else 'Cart is empty. Reply *Menu*.'
        session.state = idle_state
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    cleaned_addr = re.sub(r'\s+', ' ', str(raw_address or '')).strip()
    if extracted_phone and not (getattr(session, 'delivery_phone', '') or ''):
        _set_if_attr(session, 'delivery_phone', extracted_phone)

    if len(cleaned_addr) < 3:
        msg = (
            'Name aur Address bhejein (e.g. *Ali, House 12*):'
            if lang == 'ur'
            else 'Send Name and Address (e.g. *Ali, House 12*):'
        )
        session.state = awaiting_addr_state
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    _set_if_attr(session, 'delivery_address', cleaned_addr[:255])

    if interactive_checkout_direct:
        session.save()
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    contact_phone = _resolve_contact_phone(session)
    summary = _format_order_confirmation_summary(
        config.restaurant,
        cart_items,
        total,
        getattr(session, 'order_type', Order.TYPE_DELIVERY) or Order.TYPE_DELIVERY,
        getattr(session, 'delivery_address', '') or '',
        contact_phone,
        lang=lang,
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
            ('act_confirm_final', 'Confirm'),
            ('act_add_more', 'Add More'),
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
    base_url: str = '',
) -> None:
    restaurant = config.restaurant
    lang = getattr(session, 'preferred_language', None) or 'en'
    act = str(action_id or '').strip()
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')

    if act.startswith('item_'):
        try:
            item_id = int(act[5:])
        except ValueError:
            _send_menu_and_link(config, session, sender_phone, base_url=base_url)
            return
        menu_item = MenuItem.objects.filter(
            id=item_id,
            restaurant=restaurant,
            availability_status=MenuItem.STATUS_AVAILABLE,
        ).first()
        if not menu_item:
            msg = 'Item available nahi hai.' if lang == 'ur' else 'Item unavailable.'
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
        prefix = f'1x {menu_item.name} add ho gaya.' if lang == 'ur' else f'Added 1x {menu_item.name}.'
        _send_cart_review(config, session, sender_phone, prefix=prefix)
        return

    if act in {'act_add_more', 'act_show_menu'}:
        _send_menu_and_link(config, session, sender_phone, base_url=base_url)
        return

    if act == 'act_cancel':
        _set_if_attr(session, 'cart_json', [])
        session.state = idle_state
        _set_if_attr(session, 'delivery_address', '')
        _set_if_attr(session, 'delivery_phone', '')
        msg = 'Order cancel ho gaya.' if lang == 'ur' else 'Order cancelled.'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if act == 'act_checkout':
        _set_if_attr(session, 'order_type', Order.TYPE_DELIVERY)
        session.state = awaiting_addr_state
        display_msg = (
            'Name aur Address bhejein (e.g. *Ali, House 12*):'
            if lang == 'ur'
            else 'Send Name and Address (e.g. *Ali, House 12*):'
        )
        _set_if_attr(session, 'last_bot_prompt', f'[INTERACTIVE] {display_msg}')
        _append_history(session, 'assistant', display_msg)
        session.save()
        send_text_message(config, sender_phone, display_msg)
        return

    if act == 'act_confirm_final':
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    _send_menu_and_link(config, session, sender_phone, base_url=base_url)


def _apply_parsed_intent(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    sender_phone: str,
    sender_name: str,
    msg_id: str,
    parsed: dict,
    base_url: str = '',
    raw_user_text: str = '',
) -> None:
    restaurant = config.restaurant
    lang = getattr(session, 'preferred_language', None) or 'en'
    intent = parsed.get('intent', 'unclear')
    items_req = parsed.get('items') or []
    ext_address = parsed.get('address')
    ext_phone = parsed.get('phone')
    idle_state = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')

    if ext_phone and _has_real_phone(ext_phone):
        _set_if_attr(session, 'delivery_phone', ext_phone[:32])

    if intent in {'greet', 'show_menu', 'recommend'}:
        _send_menu_and_link(config, session, sender_phone, base_url=base_url)
        return

    if intent == 'show_cart':
        _send_cart_review(config, session, sender_phone)
        return

    if intent in {'add_items', 'update_items'}:
        keep_cart = _should_keep_existing_cart(raw_user_text, session) and (intent != 'update_items')
        should_replace_cart = not keep_cart
        updated_cart, changed = _add_items_to_cart(
            restaurant,
            getattr(session, 'cart_json', []),
            items_req,
            replace_qty=should_replace_cart,
            replace_cart=should_replace_cart,
        )
        _set_if_attr(session, 'cart_json', updated_cart)
        if not changed:
            _send_menu_and_link(config, session, sender_phone, base_url=base_url)
            return

        if lang == 'ur':
            prefix = f"Update: {', '.join(changed)}." if should_replace_cart else f"Added: {', '.join(changed)}."
        else:
            prefix = f"Updated: {', '.join(changed)}." if should_replace_cart else f"Added: {', '.join(changed)}."
        _send_cart_review(config, session, sender_phone, prefix=prefix)
        return

    if intent == 'remove_items':
        cart_items, _ = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
        if not cart_items:
            _send_menu_and_link(config, session, sender_phone, base_url=base_url)
            return
        updated_cart, removed = _remove_items_from_cart(restaurant, cart_items, items_req)
        _set_if_attr(session, 'cart_json', updated_cart)
        prefix = f"Removed: {', '.join(removed)}." if removed else 'Cart updated.'
        _send_cart_review(config, session, sender_phone, prefix=prefix)
        return

    if intent == 'cancel':
        _set_if_attr(session, 'cart_json', [])
        session.state = idle_state
        _set_if_attr(session, 'delivery_address', '')
        _set_if_attr(session, 'delivery_phone', '')
        msg = 'Order cancel ho gaya.' if lang == 'ur' else 'Order cancelled.'
        _set_if_attr(session, 'last_bot_prompt', msg)
        _append_history(session, 'assistant', msg)
        session.save()
        send_text_message(config, sender_phone, msg)
        return

    if intent == 'set_address':
        _handle_address_or_table_submission(
            config,
            session,
            sender_phone,
            sender_name,
            msg_id,
            ext_address or '',
            extracted_phone=ext_phone,
            interactive_checkout_direct=True,
        )
        return

    if intent == 'confirm_order':
        _finalize_and_create_order(config, session, sender_phone, sender_name, msg_id)
        return

    msg = 'Item naam ya *Menu* bhejein.' if lang == 'ur' else 'Send item name or *Menu*.'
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
    cleaned = str(text or '').strip().lower()
    if not cleaned or not re.fullmatch(r'[\d\s,andaurx×]+', cleaned):
        return False

    nums = [int(n) for n in re.findall(r'\b(\d+)\b', cleaned) if int(n) > 0]
    if not nums:
        return False

    lang = getattr(session, 'preferred_language', None) or 'en'
    _, flat_items, _ = _build_menu_catalog_and_sections(config.restaurant, lang)
    by_num = {entry['num']: entry for entry in flat_items}

    matched_reqs = [{'id': by_num[n]['id'], 'qty': 1} for n in nums if n in by_num]
    if not matched_reqs:
        return False

    updated_cart, changed = _add_items_to_cart(
        config.restaurant,
        getattr(session, 'cart_json', []),
        matched_reqs,
    )
    _set_if_attr(session, 'cart_json', updated_cart)
    prefix = f"Added: {', '.join(changed)}." if changed else 'Cart updated.'
    _send_cart_review(config, session, sender_phone, prefix=prefix)
    return True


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
        return

    if msg_id:
        send_typing_indicator(config, msg_id)

    incoming_dt = _parse_incoming_timestamp(incoming_timestamp)
    _reset_session_if_expired_60_days(session, now=incoming_dt)

    if msg_id:
        _set_if_attr(session, 'last_message_id', msg_id[:120])
    if sender_name and not (getattr(session, 'customer_name', '') or ''):
        _set_if_attr(session, 'customer_name', sender_name[:120])
    _set_if_attr(session, 'last_incoming_message_at', incoming_dt)

    if msg_type in {'interactive', 'button'}:
        _append_history(session, 'user', f'[button] {msg_payload}')
        _handle_interactive_action(config, session, sender_phone, sender_name, msg_id, msg_payload, base_url=base_url)
        return

    raw_text = str(msg_payload or '').strip()
    if not raw_text:
        session.save()
        _send_menu_and_link(config, session, sender_phone, base_url=base_url)
        return

    _detect_language_mode(raw_text, session)
    _append_history(session, 'user', raw_text)
    lower = re.sub(r'\s+', ' ', raw_text.lower()).strip()

    if _is_greeting_or_menu_typo(lower, restaurant_slug=restaurant.slug):
        _send_menu_and_link(config, session, sender_phone, base_url=base_url)
        return

    awaiting_addr_state = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')
    last_bot_prompt = getattr(session, 'last_bot_prompt', '') or ''
    if (
        session.state == awaiting_addr_state
        and str(last_bot_prompt).startswith('[INTERACTIVE]')
        and lower not in {'cancel', 'cancel order', 'menu'}
    ):
        extracted_name = sender_name
        addr_text = raw_text
        if ',' in raw_text:
            first_part, rest_part = raw_text.split(',', 1)
            if 2 <= len(first_part.strip()) <= 50 and len(rest_part.strip()) >= 3:
                extracted_name = first_part.strip()
                addr_text = rest_part.strip()
                _set_if_attr(session, 'customer_name', extracted_name[:120])

        _handle_address_or_table_submission(
            config,
            session,
            sender_phone,
            extracted_name,
            msg_id,
            addr_text,
            extracted_phone=_extract_phone_candidate(raw_text),
            interactive_checkout_direct=True,
        )
        return

    if _handle_numbered_reply_if_applicable(config, session, sender_phone, lower):
        return

    menu_items = _get_available_menu_items(restaurant)
    cart_items, _, _ = _recalculate_cart(restaurant, getattr(session, 'cart_json', []))
    _set_if_attr(session, 'cart_json', cart_items)

    det_matches = _match_menu_items_deterministically(raw_text, menu_items)
    if det_matches:
        keep_cart = _should_keep_existing_cart(raw_text, session)
        parsed = {
            'intent': 'add_items' if keep_cart else 'update_items',
            'items': det_matches,
            'delivery_type': None,
            'address': None,
            'phone': _extract_phone_candidate(raw_text),
            'reply': '',
        }
    else:
        parsed = parse_whatsapp_message(
            user_text=raw_text,
            restaurant_name=restaurant.name,
            menu_items=menu_items,
            cart_items=cart_items,
            conversation_history=getattr(session, 'conversation_history', []),
            current_state=session.state,
            has_cart_items=bool(cart_items),
            last_bot_prompt=last_bot_prompt,
            delivery_type=getattr(session, 'order_type', None),
            known_address=getattr(session, 'delivery_address', '') or '',
            known_phone=_resolve_contact_phone(session),
        )
        if not parsed or parsed.get('intent') == 'fallback':
            parsed = _deterministic_fallback_parse(
                raw_text,
                menu_items,
                cart_items,
                session,
                restaurant_slug=restaurant.slug,
            )

    _apply_parsed_intent(
        config=config,
        session=session,
        sender_phone=sender_phone,
        sender_name=sender_name,
        msg_id=msg_id,
        parsed=parsed,
        base_url=base_url,
        raw_user_text=raw_text,
    )


def send_order_status_notification(config: WhatsAppConfig | None, order: Order) -> dict:
    """
    Send a WhatsApp status update message to the customer when an order moves
    to confirmed, preparing (in kitchen), ready, completed, or cancelled.
    """
    restaurant = getattr(order, 'restaurant', None)
    active_config = config
    if not active_config and restaurant is not None:
        active_config = WhatsAppConfig.objects.filter(
            restaurant=restaurant,
            is_enabled=True,
        ).first()

    if not active_config or not active_config.is_enabled:
        logger.warning('[WhatsApp Status SMS] Skipped for order=%s: WhatsApp disabled.', getattr(order, 'order_code', ''))
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'WhatsApp config is disabled.'}

    target_restaurant = restaurant or active_config.restaurant
    raw_phone = str(getattr(order, 'customer_phone', '') or '').strip()
    clean_phone = _recipient_id(raw_phone)
    if not clean_phone:
        logger.warning('[WhatsApp Status SMS] Skipped for order=%s: No customer phone.', getattr(order, 'order_code', ''))
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'Order has no customer phone.'}

    session = (
        WhatsAppSession.objects.filter(
            restaurant=target_restaurant,
            customer_phone__in=[raw_phone, clean_phone, f'+{clean_phone}'],
        )
        .order_by('-last_incoming_message_at')
        .first()
    )

    status_messages = {
        Order.STATUS_PENDING: f'*{target_restaurant.name}* — Order *{order.order_code}* received and pending confirmation.',
        Order.STATUS_CONFIRMED: f'*{target_restaurant.name}* — Order *{order.order_code}* has been confirmed!',
        Order.STATUS_PREPARING: f'*{target_restaurant.name}* — Order *{order.order_code}* is now being prepared in the kitchen.',
        Order.STATUS_READY: f'*{target_restaurant.name}* — Order *{order.order_code}* is ready!',
        Order.STATUS_COMPLETED: f'*{target_restaurant.name}* — Order *{order.order_code}* has been completed. Thank you!',
        Order.STATUS_CANCELLED: f'*{target_restaurant.name}* — Order *{order.order_code}* has been cancelled.',
    }
    body_text = status_messages.get(
        order.status,
        f'*{target_restaurant.name}* — Order *{order.order_code}* status updated to *{order.status}*.',
    )

    try:
        if session is not None:
            res = send_session_guarded_message(active_config, session, clean_phone, body_text)
        else:
            res = send_text_message(active_config, clean_phone, body_text)

        if not res.get('ok'):
            logger.error(
                '[WhatsApp Status SMS] Failed for order=%s phone=%s: %s',
                getattr(order, 'order_code', ''),
                clean_phone,
                res.get('error'),
            )
        else:
            logger.info(
                '[WhatsApp Status SMS] Sent for order=%s status=%s phone=%s',
                getattr(order, 'order_code', ''),
                order.status,
                clean_phone,
            )
        return res
    except Exception as exc:
        logger.exception('[WhatsApp Status SMS] Exception for order=%s: %s', getattr(order, 'order_code', ''), exc)
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': str(exc)}